"""vMLX chats (local-model chat app, `~/Library/Application Support/vmlx/chats.db`) -> events
(product `vmlx`).

Raw shape: SQLite. `chats` (id, title, model_id, model_path, created_at, updated_at), `messages`
(id, chat_id, role, content, timestamp in ms, reasoning_content, tool_calls_json, tool_call_id, ...),
`chat_overrides` (per-chat settings, with an optional system prompt). The other tables hold app
settings, model servers, built-in prompt templates, and image generations.

- One chat = one session. One message row = one `message` event with the row's own `role`
  (`system` rows are `system_prompt`; a row with `tool_call_id` is a `tool_result`), preceded by a
  `thinking` event when the row has `reasoning_content`. The other columns of the row go to
  `content_json`.
- A chat's override system prompt, when set, is a `system_prompt` event after the session event.
- `image_generations.prompt` rows, when present, become user/message events in a session per image
  session (`source_flags.table = "image_generations"`).
"""
import collections, json, os, sqlite3

from common import ROOT, EventWriter, eid, js, lake_rel, to_ts

PRODUCT = "vmlx"
DB = os.path.join(ROOT, "lake/raw/20261110c/macLive/vmlxChats.sqlite")
REPORTS = os.path.join(ROOT, "warehouse/reports")
JSON_COLS = ("warnings_json", "metrics_json", "tool_calls_json", "reasoning_segments_json", "tool_calls_oai_json",
             "tool_results_oai_json")


def main():
    con = sqlite3.connect(f"file:{DB}?mode=ro&immutable=1", uri=True)
    con.row_factory = sqlite3.Row
    rel = lake_rel(DB)
    w = EventWriter(PRODUCT)
    stats, copies = collections.Counter(), {}
    overrides = {r["chat_id"]: dict(r) for r in con.execute("select * from chat_overrides")}
    for chat in con.execute("select * from chats order by created_at"):
        cid = chat["id"]
        msgs = con.execute("select * from messages where chat_id = ? order by timestamp, rowid", [cid]).fetchall()
        copies[cid] = {"chosen": rel, "candidates": [{"path": rel, "records": len(msgs), "relation": "chosen"}]}
        model = os.path.basename(chat["model_path"]) if chat["model_path"] else chat["model_id"]
        base = dict(client=None, host="mac", session_id=cid, session_title=chat["title"], is_subagent=False,
                    lake_path=rel)
        over = overrides.get(cid) or {}
        w.add(event_id=eid(PRODUCT, cid, "session"), seq=0, role="meta", kind="meta", ts_utc=to_ts(chat["created_at"]),
              model=model, content_json=js({"chat": dict(chat), "messages": len(msgs), "overrides":
                                            {k: v for k, v in over.items() if v is not None and k != "system_prompt"}}),
              locator=f"chats.id={cid}", **base)
        stats["sessions"] += 1
        seq = 0
        if over.get("system_prompt"):
            seq += 1
            w.add(event_id=eid(PRODUCT, cid, "overrideSystemPrompt"), seq=seq, role="system", kind="system_prompt",
                  text=over["system_prompt"], source_flags=js({"table": "chat_overrides"}),
                  locator=f"chat_overrides.chat_id={cid}", **base)
        for m in msgs:
            loc = f"messages.id={m['id']}"
            role = m["role"]
            extra = {}
            for k in m.keys():
                if k in ("id", "chat_id", "role", "content", "timestamp", "reasoning_content") or m[k] is None:
                    continue
                v = m[k]
                if k in JSON_COLS and isinstance(v, str):
                    try:
                        v = json.loads(v)
                    except ValueError:
                        pass
                extra[k] = v
            if m["reasoning_content"]:
                seq += 1
                w.add(event_id=eid(PRODUCT, cid, m["id"], "reasoning"), seq=seq, native_id=m["id"],
                      ts_utc=to_ts(m["timestamp"]), role=role, kind="thinking", model=model if role == "assistant" else None,
                      text=m["reasoning_content"], locator=loc + "#reasoning_content", **base)
                stats[f"{role}/thinking"] += 1
            kind = "system_prompt" if role == "system" else "tool_result" if m["tool_call_id"] else "message"
            seq += 1
            w.add(event_id=eid(PRODUCT, cid, m["id"]), seq=seq, native_id=m["id"], ts_utc=to_ts(m["timestamp"]),
                  role=role, kind=kind, model=model if role == "assistant" else None,
                  text=m["content"] if m["content"] != "" else None, content_json=js(extra), locator=loc, **base)
            stats[f"{role}/{kind}"] += 1
    for s in con.execute("select * from image_sessions order by created_at"):
        sid = f"image:{s['id']}"
        gens = con.execute("select * from image_generations where session_id = ? order by created_at", [s["id"]]).fetchall()
        copies[sid] = {"chosen": rel, "candidates": [{"path": rel, "records": len(gens), "relation": "chosen"}]}
        base = dict(client=None, host="mac", session_id=sid, is_subagent=False, lake_path=rel)
        w.add(event_id=eid(PRODUCT, sid, "session"), seq=0, role="meta", kind="meta", ts_utc=to_ts(s["created_at"]),
              model=s["model_name"], content_json=js(dict(s)), locator=f"image_sessions.id={s['id']}", **base)
        stats["sessions"] += 1
        for seq, g in enumerate(gens, 1):
            w.add(event_id=eid(PRODUCT, sid, g["id"]), seq=seq, native_id=g["id"], ts_utc=to_ts(g["created_at"]),
                  role="user", kind="message", model=g["model_name"], text=g["prompt"] or None,
                  content_json=js({k: g[k] for k in g.keys() if k not in ("id", "session_id", "prompt") and g[k] is not None}),
                  attachments=js([{"type": "image", "path": g["image_path"]}]),
                  source_flags=js({"table": "image_generations"}), locator=f"image_generations.id={g['id']}", **base)
            stats["user/message"] += 1
    total = w.close()
    os.makedirs(REPORTS, exist_ok=True)
    with open(os.path.join(REPORTS, "vmlxCopies.json"), "w", encoding="utf-8") as fh:
        json.dump(copies, fh, indent=1)
    print(f"[{PRODUCT}] {dict(stats)}; events {total}")
    return total


if __name__ == "__main__":
    main()
