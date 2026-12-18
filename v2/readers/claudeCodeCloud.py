"""Claude Code cloud export (`claude_code_cloud-000.zip` of the Anthropic account export) -> events
(product `claudeCodeCloud`).

Raw shape: JSON files, each `{"claude_code_cloud": [...]}`.
- `channel_session_transcripts.json`: one item per message of an agent session (`session_id`
  "cse_..."), with `role` and a list of content blocks (text, tool_use, tool_result).
- `channels/messages.json`: the chat of a channel. A message has an author (account, agent, or
  routine), text or a notice, attachments, and reply pointers.
- `routines.json` and `routine_runs.json`: scheduled prompts and the log of their runs.
- `channels/channels.json`, `agents.json`, `channels/memberships.json`, `channel_memory_files.json`:
  channel-level facts.

How the items become sessions
- One session per `cse_...` id: its transcript items in file order.
- One session per channel (`session_id` = channel id): each chat message is an event. The file has
  no role field, so `role` comes from the author: an account -> user, an agent -> assistant, no
  author -> meta. A notice is `kind="meta"`. Memory files of the channel follow as meta events.
- One session per routine (`session_id` = routine id): the routine with its prompt as `text`, then
  one meta event per run. A run names the `cse_...` session it started (`source_flags.runSessionId`);
  the export holds no transcript for those sessions.
- `project_files.json` is a file listing with no message content and is not read.

The reader uses the unpacked copy when it matches the zip byte for byte, so `lake_path` and
`locator` point at a plain JSON file.
"""
import collections, glob, json, os, zipfile

from common import RAW, ROOT, EventWriter, eid, js, lake_rel, snapshot_of, to_ts

REPORTS = os.path.join(ROOT, "warehouse/reports")
PRODUCT = "claudeCodeCloud"
ZIPS = os.path.join(RAW, "gathered/claudeHistoryReview/exports/*/claude_code_cloud-*.zip")
DYN_ZIPS = os.path.join(ROOT, "lake/raw/*/exportArchives/*/*claude_code_cloud*.zip")
DYN_DEEP_ZIPS = os.path.join(ROOT, "lake/raw/*/exportArchives/**/*claude_code_cloud*.zip")
KEY = "claude_code_cloud"
BLOCK_KIND = {
    "text": "message",
    "tool_use": "tool_call",
    "tool_result": "tool_result",
    "thinking": "thinking",
    "redacted_thinking": "thinking",
}


def find_cloud_zips(base_root=None):
    """Discover all claude_code_cloud zips across snapshots, newest snapshot first."""
    root = base_root or ROOT
    raw_root = os.path.join(root, "lake/raw")
    if base_root:
        z1 = os.path.join(base_root, "lake/raw", os.environ.get("AICORPUS_SNAPSHOT", "20261110"),
                          "gathered/claudeHistoryReview/exports/*/claude_code_cloud-*.zip")
        z2 = os.path.join(base_root, "lake/raw/*/exportArchives/*/*claude_code_cloud*.zip")
        z3 = os.path.join(base_root, "lake/raw/*/exportArchives/**/*claude_code_cloud*.zip")
        found = set(glob.glob(z1)) | set(glob.glob(z2)) | set(glob.glob(z3, recursive=True))
    else:
        found = set(glob.glob(ZIPS)) | set(glob.glob(DYN_ZIPS)) | set(glob.glob(DYN_DEEP_ZIPS, recursive=True))
    return sorted(found, key=lambda p: (snapshot_of(p, raw_root=raw_root), p), reverse=True)


def _resolve_account(data, zpath):
    """Infer account UUID/email from cloud export records or sibling light_metadata zip."""
    get = lambda name: data.get(f"{KEY}/{name}", [])
    for src_name, field in (
        ("channels/memberships.json", "account_uuid"),
        ("channels/channels.json", "owner_account_uuid"),
        ("channels/channels.json", "created_by_account_uuid"),
        ("project_files.json", "account_uuid"),
        ("channel_memory_files.json", "account_uuid"),
    ):
        for item in get(src_name):
            if isinstance(item, dict) and item.get(field):
                return item[field]
    # Check sibling light_metadata-*.zip in the same flattened prefix or directory
    parent = os.path.dirname(zpath)
    base = os.path.basename(zpath)
    sibling_pats = []
    if "__" in base:
        prefix = base.rsplit("__", 1)[0]
        sibling_pats.append(os.path.join(parent, f"{prefix}__light_metadata-*.zip"))
    sibling_pats.append(os.path.join(parent, "light_metadata-*.zip"))
    for pat in sibling_pats:
        for lm in sorted(glob.glob(pat)):
            try:
                with zipfile.ZipFile(lm) as zf:
                    if "users.json" in zf.namelist():
                        users = json.loads(zf.read("users.json"))
                        if isinstance(users, list) and users:
                            return users[0].get("uuid") or users[0].get("email_address")
            except Exception:
                pass
    if "__" in base:
        parts = base.split("__")
        if "anthropic" in parts:
            idx = parts.index("anthropic")
            if idx + 1 < len(parts) - 1:
                return parts[idx + 1]
    return None


def _thinking_text_and_source(block):
    raw = block.get("thinking")
    if isinstance(raw, str) and raw.strip():
        return raw, None
    summaries = block.get("summaries")
    if isinstance(summaries, list):
        parts = []
        for item in summaries:
            if isinstance(item, dict) and isinstance(item.get("summary"), str) and item["summary"].strip():
                parts.append(item["summary"].strip())
            elif isinstance(item, str) and item.strip():
                parts.append(item.strip())
        if parts:
            return "\n".join(parts), "summaries"
    if raw is not None:
        return raw, None
    return block.get("text"), None


def load(zpath):
    """Return ({member: items}, {member: path the items were read from}, copies report)."""
    data, source, copies = {}, {}, {}
    unpacked = os.path.dirname(zpath).removesuffix("raw")
    with zipfile.ZipFile(zpath) as z:
        for member in z.namelist():
            if member.endswith("/") or not member.endswith(".json"):
                continue
            raw = z.read(member)
            plain = os.path.join(unpacked, member)
            same = os.path.exists(plain) and open(plain, "rb").read() == raw
            source[member] = plain if same else f"{zpath}!{member}"
            data[member] = json.loads(raw).get(KEY) or []
            cands = [{"path": lake_rel(zpath) + "!" + member, "records": len(data[member]),
                      "relation": "identical" if same else "chosen"}]
            if os.path.exists(plain):
                cands.append({"path": lake_rel(plain), "records": len(data[member]),
                              "relation": "chosen" if same else "differs"})
            copies[member] = {"chosen": lake_rel(plain) if same else lake_rel(zpath) + "!" + member, "candidates": cands}
    return data, source, copies


def _lake_path_of(src):
    if "!" in src:
        zpath, member = src.split("!", 1)
        return lake_rel(zpath) + "!" + member
    return lake_rel(src)


def main():
    zips = find_cloud_zips()
    if not zips:
        raise SystemExit("no claude_code_cloud zip found in the lake")
    w = EventWriter(PRODUCT)
    report, counts, unknown = {}, collections.Counter(), collections.Counter()
    seen_sessions, seen_channels, seen_routines = set(), set(), set()
    for zpath in zips:
        data, source, copies = load(zpath)
        report[lake_rel(zpath)] = copies
        get = lambda name: data.get(f"{KEY}/{name}", [])
        rel = lambda name: _lake_path_of(source.get(f"{KEY}/{name}", zpath))
        members = get("channels/memberships.json")
        account = _resolve_account(data, zpath)
        common = dict(account=account, host="cloud")
        routines = {r.get("routine_id"): r for r in get("routines.json")}
        runs_by_session = collections.defaultdict(list)
        for run in get("routine_runs.json"):
            runs_by_session[run.get("session_id")].append(run)

        # agent sessions (newest zip wins; older-only sessions are preserved)
        sessions = collections.OrderedDict()
        for i, item in enumerate(get("channel_session_transcripts.json")):
            sessions.setdefault(item.get("session_id"), []).append((i, item))
        path = rel("channel_session_transcripts.json")
        for sid, items in sessions.items():
            if sid in seen_sessions:
                counts["duplicateSessionsSkipped"] += 1
                continue
            seen_sessions.add(sid)
            counts["transcriptSessions"] += 1
            base = dict(session_id=sid, lake_path=path, **common)
            w.add(event_id=eid(PRODUCT, sid, "session"), seq=0, role="meta", kind="meta",
                  ts_utc=to_ts(items[0][1].get("created_at")), locator="session",
                  content_json=js({"sessionId": sid, "items": len(items), "firstTs": items[0][1].get("created_at"),
                                   "lastTs": items[-1][1].get("created_at"),
                                   "routineRuns": runs_by_session.get(sid)}), **base)
            seq, tools = 0, {}
            for i, item in items:
                blocks = item.get("content") if isinstance(item.get("content"), list) else [None]
                for b, block in enumerate(blocks):
                    seq += 1
                    block = block if isinstance(block, dict) else {"type": None, "raw": block}
                    bt = block.get("type")
                    kind = BLOCK_KIND.get(bt, "meta")
                    if bt not in BLOCK_KIND:
                        unknown[f"block:{bt}"] += 1
                    flags = {"type": bt}
                    for k in ("tool_use_id", "tool_origin", "is_error", "continues_previous_block",
                              "continues_previous_item"):
                        if block.get(k) not in (None, False):
                            flags[k] = block[k]
                    if (item.get("parts") or 1) > 1:
                        flags.update(part=item.get("part"), parts=item.get("parts"))
                    if bt == "tool_use":
                        tools[block.get("tool_use_id")] = block.get("name")
                        inp = block.get("input")
                        text = f"{block.get('name')}\n{inp if isinstance(inp, str) else json.dumps(inp, ensure_ascii=False)}"
                        flags["tool"] = block.get("name")
                    elif bt == "tool_result":
                        c = block.get("content")
                        text = "\n".join(x for x in c if isinstance(x, str)) if isinstance(c, list) else c
                        if tools.get(block.get("tool_use_id")):
                            flags["tool"] = tools[block["tool_use_id"]]
                    elif bt == "thinking":
                        text, t_src = _thinking_text_and_source(block)
                        if t_src:
                            flags["textSource"] = t_src
                    elif bt == "redacted_thinking":
                        text = block.get("thinking") or block.get("text") or ""
                        flags["redacted"] = True
                    else:
                        text = block.get("text")
                    w.add(event_id=eid(PRODUCT, sid, i, b), seq=seq, ts_utc=to_ts(item.get("created_at")),
                          role=item.get("role") or "meta", kind=kind, text=text if isinstance(text, str) else None,
                          content_json=None if bt == "text" else js({k: v for k, v in block.items() if v is not None}),
                          source_flags=js(flags), locator=f"{KEY}[{i}].content[{b}]", **base)
                    counts[f"transcript:{item.get('role')}"] += 1

        # channel chat (newest zip wins; older-only channels are preserved)
        agents = {a.get("agent_id"): a for a in get("agents.json")}
        by_channel = collections.OrderedDict()
        for i, m in enumerate(get("channels/messages.json")):
            by_channel.setdefault(m.get("channel_id"), []).append((i, m))
        channels = {c.get("channel_id"): c for c in get("channels/channels.json")}
        path = rel("channels/messages.json")
        for cid in list(dict.fromkeys(list(channels) + list(by_channel))):
            if cid in seen_channels:
                counts["duplicateChannelsSkipped"] += 1
                continue
            seen_channels.add(cid)
            counts["channels"] += 1
            ch, msgs = channels.get(cid) or {}, by_channel.get(cid, [])
            title = (ch.get("content") or {}).get("name")
            base = dict(session_id=cid, session_title=title, is_subagent=False, lake_path=path, **common)
            w.add(event_id=eid(PRODUCT, cid, "session"), seq=0, role="meta", kind="meta",
                  ts_utc=to_ts(ch.get("created_at")), locator="session", lake_path=rel("channels/channels.json"),
                  content_json=js({"channel": ch, "agent": agents.get((ch.get("agent") or {}).get("agent_id")),
                                   "memberships": [m for m in members if m.get("channel_id") == cid],
                                   "messages": len(msgs)}),
                  **{k: v for k, v in base.items() if k != "lake_path"})
            seq = 0
            for i, m in msgs:
                seq += 1
                role = "user" if m.get("author_account_uuid") else "assistant" if m.get("author_agent_id") else "meta"
                notice = m.get("notice") if isinstance(m.get("notice"), dict) else None
                text = m.get("text") if m.get("text") is not None else (notice or {}).get("text")
                flags = {"body_format": m.get("body_format"), "in_timeline": m.get("in_timeline")}
                for k in ("author_account_uuid", "author_agent_id", "author_routine_id", "relayed_from_routine_id",
                          "edited_at", "resolved_at", "resolved_by_account_uuid"):
                    if m.get(k):
                        flags[k] = m[k]
                root = m.get("thread_root_message_id")
                if root and root != m.get("message_id"):
                    flags["thread_root_message_id"] = root
                if m.get("reactions"):
                    flags["reactions"] = m["reactions"]
                w.add(event_id=eid(PRODUCT, cid, m.get("message_id") or i), seq=seq, native_id=m.get("message_id"),
                      parent_native_id=m.get("in_reply_to_message_id") or flags.get("thread_root_message_id"),
                      ts_utc=to_ts(m.get("created_at")), role=role,
                      kind="message" if m.get("body_format") == "text" else "meta", text=text,
                      content_json=js({k: v for k, v in m.items() if k != "text" and v not in (None, [], {})}),
                      attachments=js(m.get("attachments")), source_flags=js(flags),
                      locator=f"{KEY}[{i}]", **base)
                counts[f"channel:{role}"] += 1
            for i, mem in enumerate(get("channel_memory_files.json")):
                if (mem.get("channel") or title) != title:
                    continue
                seq += 1
                w.add(event_id=eid(PRODUCT, cid, "memory", i), seq=seq, role="meta", kind="meta",
                      ts_utc=to_ts(mem.get("updated_at") or mem.get("created_at")), text=mem.get("content"),
                      content_json=js({k: v for k, v in mem.items() if k != "content"}),
                      source_flags=js({"record": "channel_memory_file"}), locator=f"{KEY}[{i}]",
                      **dict(base, lake_path=rel("channel_memory_files.json")))
                counts["memoryFiles"] += 1

        # routines and their runs (newest zip wins; older-only routines are preserved)
        runs = collections.defaultdict(list)
        for i, run in enumerate(get("routine_runs.json")):
            runs[run.get("routine_id")].append((i, run))
        order = list(routines) + [r for r in runs if r not in routines]
        for j, rid in enumerate(order):
            if rid in seen_routines:
                counts["duplicateRoutinesSkipped"] += 1
                continue
            seen_routines.add(rid)
            counts["routines"] += 1
            r = routines.get(rid) or {}
            base = dict(session_id=rid, session_title=r.get("name"), is_subagent=False, **common)
            w.add(event_id=eid(PRODUCT, rid, "session"), seq=0, role="meta", kind="meta",
                  ts_utc=to_ts(r.get("created_at")), lake_path=rel("routines.json"), locator="session",
                  content_json=js({"routine": {k: v for k, v in r.items() if k != "prompt"},
                                   "runs": len(runs.get(rid, []))}), **base)
            seq = 0
            if r:
                seq += 1
                w.add(event_id=eid(PRODUCT, rid, "prompt"), seq=seq, role="meta", kind="meta",
                      ts_utc=to_ts(r.get("created_at")), text=r.get("prompt"),
                      source_flags=js({"record": "routine", "prompt_withheld": r.get("prompt_withheld"),
                                       "enabled": r.get("enabled"), "agent_id": r.get("agent_id")}),
                      lake_path=rel("routines.json"), locator=f"{KEY}[{j}].prompt", **base)
            for i, run in runs.get(rid, []):
                seq += 1
                w.add(event_id=eid(PRODUCT, rid, "run", i), seq=seq, role="meta", kind="meta",
                      ts_utc=to_ts(run.get("started_at")), content_json=js(run),
                      source_flags=js({"record": "routine_run", "status": run.get("status"),
                                       "runSessionId": run.get("session_id")}),
                      lake_path=rel("routine_runs.json"), locator=f"{KEY}[{i}]", **base)
                counts["routineRuns"] += 1
    total = w.close()
    os.makedirs(REPORTS, exist_ok=True)
    with open(os.path.join(REPORTS, "claudeCodeCloudCopies.json"), "w", encoding="utf-8") as fh:
        json.dump(report, fh, indent=1)
    print(f"[{PRODUCT}] {dict(counts)}; unknown block types: {dict(unknown)}")
    return total


if __name__ == "__main__":
    main()
