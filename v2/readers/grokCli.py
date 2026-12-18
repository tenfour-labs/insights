"""Grok CLI (live Mac copy of ~/.grok sessions) -> events.

Raw shape: `grokSessions/<url-encoded cwd>/<sessionId>/` holds
- `chat_history.jsonl`: the conversation the model sees. `type` is system, user
  (content blocks; `synthetic_reason` marks harness-added turns, `prompt_index`
  marks typed prompts), assistant (`content`, `tool_calls`, `model_id`), reasoning
  (`summary`, `encrypted_content`), tool_result (`content`, `tool_call_id`).
  No timestamps.
- `updates.jsonl`: the UI stream with timestamps. Chunk and tool records
  (`user_message_chunk`, `agent_message_chunk`, `agent_thought_chunk`, `tool_call`,
  `tool_call_update`) repeat chat_history content; they are used only to date the
  chat records and are not emitted. Every other update (hooks, turn usage,
  memory flushes, recaps, retries) is emitted as `meta`.
- `events.jsonl` (operational log), `summary.json`, `usage.json`, `signals.json`,
  `system_prompt.txt`, `prompt_context.json`, `tool_definitions.json`,
  `rewind_points.jsonl`, and tool output files: emitted as `meta`, one event per
  JSON file or JSONL line.
`<cwd>/prompt_history.jsonl` logs typed prompts with timestamps (emitted as `meta`
in their session, and used to date user records). `session_search.sqlite` is a
search index over the same sessions (a derived copy; listed in the copies report).
"""
import glob, json, os, sqlite3, urllib.parse
from collections import Counter, defaultdict

from common import RAW, EventWriter, eid, js, lake_rel, snapshot_paths, to_ts

PRODUCT = "grokCli"
BASES = (
    list(reversed(snapshot_paths("macLive/grokSessions")))
    + list(reversed(snapshot_paths("fgBackstage/grokSessions")))
    + ([os.path.expanduser("~/.grok/sessions")] if os.path.isdir(os.path.expanduser("~/.grok/sessions")) else [])
)
BASE = BASES[0] if BASES else os.path.join(RAW, "macLive/grokSessions")
REPORTS = os.path.join(os.path.expanduser("~"), "data/aiCorpus/warehouse/reports")
STREAM_DUPES = {"user_message_chunk", "agent_message_chunk", "agent_thought_chunk", "tool_call", "tool_call_update"}
SUMMARY_FILES = ("summary.json", "usage.json", "signals.json", "title_refresh_idx", "last_recap_main_turn")
USER_FLAGS = ("synthetic_reason", "prompt_index", "prior_turn_interrupt")


def read_jsonl(path):
    for n, line in enumerate(open(path, encoding="utf-8"), 1):
        if line.strip():
            yield n, json.loads(line)


def user_query(text):
    s, e = text.find("<user_query>"), text.rfind("</user_query>")
    return text[s + len("<user_query>"):e].strip() if s >= 0 and e > s else None


def select_winning_copy(cands):
    """Pick the candidate with largest chat_history.jsonl size; on ties prefer earlier root_idx (sealed lake over live)."""
    return sorted(cands, key=lambda c: (-c[0], c[1], c[2]))[0]


def extract_unflushed_stream_thoughts(updates, chat_reasoning_texts):
    """Group contiguous agent_thought_chunk runs in updates.jsonl and return any absent from chat_history.jsonl."""
    existing = [t.strip() for t in chat_reasoning_texts if isinstance(t, str) and t.strip()]
    existing_set = set(existing)
    runs = []
    cur_lines, cur_texts, cur_ts, cur_raw = [], [], None, []

    def _flush():
        if not cur_texts:
            return
        joined = "".join(cur_texts)
        norm = joined.strip()
        if norm and norm not in existing_set and not any(norm in ex for ex in existing):
            runs.append({
                "text": joined,
                "start_line": cur_lines[0],
                "end_line": cur_lines[-1],
                "ts": cur_ts,
                "chunks": list(cur_raw),
            })
        cur_lines.clear()
        cur_texts.clear()
        cur_raw.clear()

    for n, u in updates:
        up = (u.get("params") or {}).get("update") or {}
        if up.get("sessionUpdate") == "agent_thought_chunk":
            txt = (up.get("content") or {}).get("text") or ""
            if not cur_lines:
                cur_ts = ((u.get("params") or {}).get("_meta") or {}).get("agentTimestampMs") or u.get("timestamp")
            cur_lines.append(n)
            cur_texts.append(txt)
            cur_raw.append(u)
        else:
            _flush()
            cur_ts = None
    _flush()
    return runs


def main():
    w = EventWriter(PRODUCT)
    stats, unknown, not_emitted = Counter(), Counter(), Counter()
    search = {}
    for base_dir in BASES:
        sdb = os.path.join(base_dir, "session_search.sqlite")
        if os.path.isfile(sdb):
            try:
                con = sqlite3.connect(f"file:{sdb}?mode=ro&immutable=1", uri=True)
                for sid, cwd, upd, title, content in con.execute("select session_id, cwd, updated_at, title, content from session_docs"):
                    if sid not in search or len(content or "") > search[sid]["contentChars"]:
                        search[sid] = {"cwd": cwd, "updated_at": upd, "title": title, "contentChars": len(content or "")}
                con.close()
            except sqlite3.Error:
                pass
    prompts = defaultdict(list)
    seen_prompt_keys = set()
    for base_dir in BASES:
        for ph in sorted(glob.glob(os.path.join(base_dir, "*/prompt_history.jsonl"))):
            for n, d in read_jsonl(ph):
                pk = (d.get("session_id"), d.get("timestamp"), d.get("prompt"))
                if pk not in seen_prompt_keys:
                    seen_prompt_keys.add(pk)
                    prompts[d.get("session_id")].append((ph, n, d))
    copies = {}
    # Deduplicate session directories across snapshots + live ~/.grok/sessions by winning chat_history.jsonl size
    by_sid = defaultdict(list)
    for root_idx, base_dir in enumerate(BASES):
        for p in sorted(glob.glob(os.path.join(base_dir, "*/*"))):
            if os.path.isdir(p) and os.path.isfile(os.path.join(p, "chat_history.jsonl")):
                sid = os.path.basename(p)
                sz = os.path.getsize(os.path.join(p, "chat_history.jsonl"))
                by_sid[sid].append((sz, root_idx, p))
    sdirs = []
    for sid, cands in sorted(by_sid.items()):
        sdirs.append(select_winning_copy(cands)[2])
    for sdir in sdirs:
        sid = os.path.basename(sdir)
        cwd_dir = urllib.parse.unquote(os.path.basename(os.path.dirname(sdir)))
        chat = os.path.join(sdir, "chat_history.jsonl")
        summ = {}
        for name in SUMMARY_FILES:
            p = os.path.join(sdir, name)
            if os.path.exists(p):
                raw = open(p, encoding="utf-8").read()
                try:
                    summ[name] = json.loads(raw)
                except ValueError:
                    summ[name] = raw
        s = summ.get("summary.json") or {}
        cwd = (s.get("info") or {}).get("cwd") or cwd_dir
        # timestamps for chat records, taken from the UI stream and the prompt log
        tool_ts, text_ts = {}, defaultdict(list)
        upd_path = os.path.join(sdir, "updates.jsonl")
        updates = list(read_jsonl(upd_path)) if os.path.exists(upd_path) else []
        for n, u in updates:
            up = (u.get("params") or {}).get("update") or {}
            t = up.get("sessionUpdate")
            ts = ((u.get("params") or {}).get("_meta") or {}).get("agentTimestampMs") or u.get("timestamp")
            if t == "tool_call" and up.get("toolCallId"):
                tool_ts.setdefault(up["toolCallId"], ts)
            elif t == "tool_call_update" and up.get("toolCallId"):
                tool_ts[up["toolCallId"] + "#result"] = ts
            elif t in ("user_message_chunk", "agent_message_chunk", "agent_thought_chunk"):
                text_ts[((up.get("content") or {}).get("text") or "").strip()].append(ts)
        for ph, n, d in prompts.get(sid, []):
            text_ts[(d.get("prompt") or "").strip()].insert(0, d.get("timestamp"))
        base = dict(client="cli", host=("fgBackstage" if "/fgBackstage/" in chat else "mac"), session_id=sid,
                    session_title=s.get("generated_title") or s.get("session_summary") or (search.get(sid) or {}).get("title") or None,
                    is_subagent=False, cwd=cwd)
        rel_chat = lake_rel(chat)
        smeta = dict(summ, sessionSearch=search.get(sid), cwdFolder=cwd_dir)
        w.add(event_id=eid(PRODUCT, sid, "meta"), seq=0, role="meta", kind="meta", ts_utc=to_ts(s.get("created_at")),
              model=s.get("current_model_id"), content_json=js(smeta), on_main_path=True, lake_path=rel_chat,
              locator="session folder", **base)
        seq = 0
        n_chat = 0
        chat_reasoning_texts = []
        for n, d in read_jsonl(chat):
            n_chat += 1
            t = d.get("type")
            loc = f"chat_history.jsonl:line:{n}"
            evs = []
            if t == "system":
                evs.append(("system", "system_prompt", d.get("content"), None, None, {}, None))
            elif t == "user":
                c = d.get("content")
                texts, att, other = [], [], []
                for b in c if isinstance(c, list) else []:
                    if b.get("type") == "text":
                        texts.append(b.get("text") or "")
                    elif b.get("type") in ("image", "image_url", "file"):
                        att.append(b)
                    else:
                        other.append(b)
                if other:
                    unknown[f"userBlock:{','.join(sorted(set(b.get('type') for b in other)))}"] += 1
                text = "\n".join(texts) if isinstance(c, list) else c
                flags = {k: d[k] for k in USER_FLAGS if k in d}
                ts = None
                q = user_query(text or "")
                if q is not None and text_ts.get(q):
                    ts = text_ts[q][0]
                evs.append(("user", "message", text, js(c) if isinstance(c, list) and (len(c) > 1 or att or other) else None,
                            js(att), flags, ts))
            elif t == "assistant":
                fl = {k: d[k] for k in ("model_fingerprint", "reasoning_effort") if d.get(k)}
                content = d.get("content")
                tcs = d.get("tool_calls") or []
                if content or not tcs:
                    tsl = text_ts.get((content or "").strip()) if isinstance(content, str) else None
                    evs.append(("assistant", "message", content, None if isinstance(content, str) else js(content), None,
                                fl, tsl[0] if tsl else None))
                for tc in tcs:
                    evs.append(("assistant", "tool_call", f"{tc.get('name')}\n{tc.get('arguments')}", js(tc), None,
                                dict(fl, tool=tc.get("name")), tool_ts.get(tc.get("id"))))
            elif t == "reasoning":
                summary = "\n".join(x.get("text") or "" for x in d.get("summary") or [] if isinstance(x, dict))
                if summary:
                    chat_reasoning_texts.append(summary)
                tsl = text_ts.get(summary.strip())
                evs.append(("assistant", "thinking", summary or None, js(d), None,
                            {"status": d.get("status")} if d.get("status") else {}, tsl[0] if tsl else None))
            elif t == "tool_result":
                c = d.get("content")
                evs.append(("tool", "tool_result", c if isinstance(c, str) else json.dumps(c, ensure_ascii=False),
                            None if isinstance(c, str) else js(c), None, {"tool_call_id": d.get("tool_call_id")},
                            tool_ts.get(f"{d.get('tool_call_id')}#result")))
            else:
                unknown[f"chat:{t}"] += 1
                evs.append(("meta", "meta", None, js(d), None, {"type": t}, None))
            for bi, (role, kind, text, cj, att, fl, ts) in enumerate(evs):
                seq += 1
                stats[f"{role}:{kind}"] += 1
                w.add(event_id=eid(PRODUCT, sid, n, bi), seq=seq, native_id=d.get("id"), ts_utc=to_ts(ts),
                      role=role, kind=kind, model=d.get("model_id") if role == "assistant" else None, text=text,
                      content_json=cj, attachments=att, source_flags=js(dict(fl, chatType=t)), on_main_path=True,
                      lake_path=rel_chat, locator=loc + (f"#{bi}" if bi else ""), **base)
        # Preserve any streamed agent_thought_chunk runs that were interrupted before flushing to chat_history.jsonl
        for run in extract_unflushed_stream_thoughts(updates, chat_reasoning_texts):
            seq += 1
            stats["assistant:thinking:streamOnly"] += 1
            w.add(event_id=eid(PRODUCT, sid, "updates_thought", run["start_line"]), seq=seq,
                  role="assistant", kind="thinking", ts_utc=to_ts(run["ts"]),
                  model=s.get("current_model_id"), text=run["text"],
                  content_json=js({"startLine": run["start_line"], "endLine": run["end_line"], "chunks": run["chunks"]}),
                  source_flags=js({"file": "updates.jsonl", "sessionUpdate": "agent_thought_chunk", "streamOnly": True}),
                  on_main_path=True, lake_path=lake_rel(upd_path),
                  locator=f"updates.jsonl:lines:{run['start_line']}-{run['end_line']}", **base)
        # non-duplicate UI updates
        for n, u in updates:
            up = (u.get("params") or {}).get("update") or {}
            t = up.get("sessionUpdate")
            if t in STREAM_DUPES:
                not_emitted[f"updates:{t}"] += 1
                continue
            seq += 1
            stats["meta:update"] += 1
            w.add(event_id=eid(PRODUCT, sid, "updates", n), seq=seq, role="meta", kind="meta",
                  ts_utc=to_ts(((u.get("params") or {}).get("_meta") or {}).get("agentTimestampMs") or u.get("timestamp")),
                  content_json=js(u), source_flags=js({"file": "updates.jsonl", "sessionUpdate": t}),
                  lake_path=lake_rel(upd_path), locator=f"updates.jsonl:line:{n}", **base)
        # typed-prompt log
        for ph, n, d in prompts.get(sid, []):
            seq += 1
            stats["meta:prompt_history"] += 1
            w.add(event_id=eid(PRODUCT, sid, "prompt_history", n), seq=seq, role="meta", kind="meta",
                  ts_utc=to_ts(d.get("timestamp")), text=d.get("prompt"),
                  source_flags=js({"file": "prompt_history.jsonl", "is_bash": d.get("is_bash")}),
                  lake_path=lake_rel(ph), locator=f"prompt_history.jsonl:line:{n}", **base)
        # every other file in the session folder
        for p in sorted(glob.glob(os.path.join(sdir, "*"))):
            name = os.path.basename(p)
            if (name in ("chat_history.jsonl", "updates.jsonl") or name in SUMMARY_FILES or name.endswith(".lock")
                    or os.path.isdir(p) or os.path.getsize(p) == 0):
                continue
            rel = lake_rel(p)
            if name.endswith(".jsonl"):
                for n, d in read_jsonl(p):
                    seq += 1
                    stats[f"meta:{name}"] += 1
                    w.add(event_id=eid(PRODUCT, sid, name, n), seq=seq, role="meta", kind="meta",
                          ts_utc=to_ts(d.get("ts") or d.get("created_at") or d.get("timestamp")), content_json=js(d),
                          source_flags=js({"file": name, "type": d.get("type")}), lake_path=rel,
                          locator=f"{name}:line:{n}", **base)
            else:
                raw = open(p, encoding="utf-8", errors="replace").read()
                try:
                    cj, text = js(json.loads(raw)), None
                except ValueError:
                    cj, text = None, raw
                seq += 1
                stats["meta:file"] += 1
                w.add(event_id=eid(PRODUCT, sid, name), seq=seq, role="meta", kind="meta", text=text, content_json=cj,
                      source_flags=js({"file": name}), lake_path=rel, locator=name, **base)
        copies[sid] = {"candidates": [{"path": rel_chat, "records": n_chat},
                                      {"path": lake_rel(os.path.join(BASE, "session_search.sqlite")) + f"#session_docs:{sid}",
                                       "records": 1 if sid in search else 0, "recordUnit": "search document"}],
                       "chosen": rel_chat}
    missing = set(search) - set(copies)
    if missing:
        print(f"[grokCli] sessions only in the search index (not emitted): {sorted(missing)}")
    total = w.close()
    os.makedirs(REPORTS, exist_ok=True)
    json.dump(copies, open(os.path.join(REPORTS, "grokCliCopies.json"), "w"), indent=1)
    summary = {"sessions": len(sdirs), "events": total, "stats": dict(stats), "unknownTypes": dict(unknown),
               "notEmitted": dict(not_emitted), "searchIndexOnlySessions": sorted(missing)}
    json.dump(summary, open(os.path.join(REPORTS, "grokCliReaderStats.json"), "w"), indent=1)
    print(json.dumps(summary, indent=1))
    return total


if __name__ == "__main__":
    main()
