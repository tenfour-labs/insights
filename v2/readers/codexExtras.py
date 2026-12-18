"""Codex side stores -> events (product `codexExtras`).

The `codex` product reads the session logs. This reader looks at the stores Codex keeps beside
them and emits only text that the `codex` events do not already hold. It reads
`warehouse/events/product=codex/*.parquet` to decide, so run it after `codex.py`.

What each store holds, and who wrote the text in it
- `codexAttachments/<id>/pasted-text.txt` (22 files): text the person pasted into the Codex prompt
  box. The app saves a large paste as a file and the user message in the session log names only the
  file path. `pasted-text-attachments.json` is the app's list of those files with 2,000-character excerpts.
- `codexAttachments/<id>/goal-objective.md` (1 file): the full text of a goal whose `thread_goals`
  row and user message point at this file.
- `codexGoals.sqlite`, table `thread_goals`: one goal statement per thread with status and budget.
  The person sets a goal with a command; the model can also set one with its goal tool.
- `codexAppDb.sqlite`: the desktop app's database. `automations` holds scheduled prompts,
  `local_thread_catalog` holds a title list of threads (local, SSH hosts, and ChatGPT chats). No messages.
- `codexDrafts/`: one file, an alternative AGENTS.md.
- `codexMemories1.sqlite`, `codexMemoriesV2.sqlite`: summaries of past threads that the model wrote
  for Codex's memory feature (`stage1_outputs`) and the job queue for them. No user text.
- `codexChatgptProjects/`: working folders of ChatGPT projects opened in Codex. Each has an AGENTS.md
  stub the app wrote; the rest are files the model or tools produced (reports, audio, transcripts
  of recordings, images). No conversation log.
- `codexExternalImports.json`: the app's list of Claude Code session files it imported as Codex
  threads (source path, hash, new thread id). No text.
- `codexRealtimeVoiceContinuity.json`: per voice thread, the last few spoken turns
  (`{role, text}`) that the app keeps to resume a voice chat.

What is emitted (every comparison is an exact substring test against `codex` event text)
- A pasted-text file -> user/message unless a user-role `codex` event already holds the full text.
  `source_flags.verbatimInCodexEvents` lists the role/kind pairs of `codex` events that do hold it
  (in practice tool results, when the model read the file).
- `goal-objective.md` -> user/context_injection, under the same test.
- A `thread_goals` objective, an automation prompt, or a draft file -> emitted only when no `codex`
  event of any role holds the text (goal and automation: user/context_injection; draft: user/message).
- Voice continuity turns -> emitted with the store's own role only for a thread that has no
  session in the `codex` events.
- `source_flags.store` names the store. Every decision, emitted or not, is listed in
  `warehouse/reports/codexExtrasReport.json`.

Sessions: `session_id` is the Codex thread id when the store gives one (goals, automations with a
target thread, voice) or when a user-role `codex` event names the attachment's path (the earliest
such event decides). Otherwise it is `<store>:<item id>`. `ts_utc` is the store's own time: the
row's creation time, or the file's last-modified time from the lake manifest.
"""
import collections, glob, json, os, sqlite3

import duckdb

from common import EVENTS_DIR, ROOT, EventWriter, eid, js, lake_rel, to_ts

PRODUCT = "codexExtras"
SNAP = os.path.join(ROOT, "lake/raw/20261110c/macLive")
MANIFEST = os.path.join(ROOT, "lake/manifest/files20261110c.jsonl")
REPORTS = os.path.join(ROOT, "warehouse/reports")
HOST = "mac"


def sqlite_ro(name):
    return sqlite3.connect(f"file:{os.path.join(SNAP, name)}?mode=ro&immutable=1", uri=True)


def manifest_times():
    out = {}
    with open(MANIFEST, encoding="utf-8") as fh:
        for line in fh:
            r = json.loads(line)
            out[r["lakePath"]] = r.get("mtimeUtc")
    return out


def main():
    con = duckdb.connect()
    con.execute(f"""create temp table cx as select session_id, role, kind, cast(ts_utc as varchar) ts, text
                    from read_parquet('{EVENTS_DIR}/product=codex/*.parquet') where text is not null""")
    threads = dict(con.execute("""select session_id, any_value(session_title)
                                  from read_parquet(?) group by 1""",
                               [f"{EVENTS_DIR}/product=codex/*.parquet"]).fetchall())
    mtimes = manifest_times()

    def holders(needle):
        """role/kind -> count of `codex` events whose text contains the needle."""
        return {rk: n for rk, n in con.execute(
            "select role || '/' || kind, count(*) from cx where contains(text, ?) group by 1", [needle]).fetchall()}

    def first_user_mention(needle):
        return con.execute("""select session_id, ts from cx where role = 'user' and contains(text, ?)
                              order by ts nulls last limit 1""", [needle]).fetchone()

    items, report = [], collections.defaultdict(list)       # items: dicts ready to become events

    # ---- attachments: pasted text and goal text files
    for path in sorted(glob.glob(os.path.join(SNAP, "codexAttachments", "*", "*"))):
        folder, name = os.path.basename(os.path.dirname(path)), os.path.basename(path)
        with open(path, "rb") as fh:
            text = fh.read().decode("utf-8")
        held = holders(text)
        mention = first_user_mention(folder)
        is_goal = name == "goal-objective.md"
        emit = not any(rk.startswith("user/") for rk in held)
        report["codexAttachments"].append({"item": f"{folder}/{name}", "chars": len(text), "verbatimInCodexEvents": held,
                                           "pathNamedByUserEventOfThread": mention[0] if mention else None,
                                           "emitted": emit})
        if emit:
            items.append(dict(session=mention[0] if mention else f"codexAttachments:{folder}", native_id=folder,
                              role="user", kind="context_injection" if is_goal else "message", text=text,
                              ts=mtimes.get(lake_rel(path)), lake_path=lake_rel(path), locator="file",
                              flags={"store": "codexAttachments", "file": name, "pastedText": not is_goal or None,
                                     "goalObjective": is_goal or None, "verbatimInCodexEvents": sorted(held)},
                              cj={"originPath": f"~/.codex/attachments/{folder}/{name}"}))

    # ---- goals
    db = "codexGoals.sqlite"
    for tid, gid, objective, status, budget, used, created, updated in sqlite_ro(db).execute(
            """select thread_id, goal_id, objective, status, token_budget, tokens_used, created_at_ms, updated_at_ms
               from thread_goals order by created_at_ms"""):
        held = holders(objective)
        emit = not held
        report["codexGoals"].append({"item": tid, "chars": len(objective), "status": status,
                                     "threadInCodexEvents": tid in threads, "verbatimInCodexEvents": held,
                                     "emitted": emit})
        if emit:
            items.append(dict(session=tid, native_id=gid, role="user", kind="context_injection", text=objective,
                              ts=created, lake_path=lake_rel(os.path.join(SNAP, db)),
                              locator=f"thread_goals.thread_id={tid}",
                              flags={"store": "codexGoals", "status": status, "authorNotRecorded": True},
                              cj={"goal_id": gid, "status": status, "token_budget": budget, "tokens_used": used,
                                  "created_at_ms": created, "updated_at_ms": updated}))

    # ---- automations (scheduled prompts)
    db = "codexAppDb.sqlite"
    app = sqlite_ro(db)
    app.row_factory = sqlite3.Row
    for r in app.execute("select * from automations order by created_at"):
        held = holders(r["prompt"])
        emit = not held
        report["codexAppDb.automations"].append({"item": r["id"], "chars": len(r["prompt"]), "status": r["status"],
                                                 "kind": r["kind"], "verbatimInCodexEvents": held, "emitted": emit})
        if emit:
            items.append(dict(session=r["target_thread_id"] or f"codexAutomation:{r['id']}", native_id=r["id"],
                              role="user", kind="context_injection", text=r["prompt"], ts=r["created_at"],
                              lake_path=lake_rel(os.path.join(SNAP, db)), locator=f"automations.id={r['id']}",
                              flags={"store": "codexAppDb.automations", "status": r["status"], "automationKind": r["kind"],
                                     "authorNotRecorded": True},
                              cj={k: r[k] for k in r.keys() if k != "prompt" and r[k] is not None}))
    catalog = app.execute("""select h.host_kind, c.thread_id from local_thread_catalog c
                             join local_thread_catalog_hosts h using (host_id)""").fetchall()
    by_host = collections.Counter((kind, tid in threads) for kind, tid in catalog)
    report["codexAppDb.threadCatalog"] = [{"hostKind": k, "threadInCodexEvents": hit, "threads": n}
                                          for (k, hit), n in sorted(by_host.items())]

    # ---- drafts
    for path in sorted(glob.glob(os.path.join(SNAP, "codexDrafts", "*"))):
        if not os.path.isfile(path):
            continue
        with open(path, "rb") as fh:
            text = fh.read().decode("utf-8")
        held = holders(text)
        emit = not held
        name = os.path.basename(path)
        report["codexDrafts"].append({"item": name, "chars": len(text), "verbatimInCodexEvents": held, "emitted": emit})
        if emit:
            items.append(dict(session=f"codexDrafts:{name}", native_id=name, role="user", kind="message", text=text,
                              ts=mtimes.get(lake_rel(path)), lake_path=lake_rel(path), locator="file",
                              flags={"store": "codexDrafts", "file": name, "authorNotRecorded": True}, cj=None))

    # ---- voice continuity
    path = os.path.join(SNAP, "codexRealtimeVoiceContinuity.json")
    if os.path.exists(path):
        with open(path, encoding="utf-8") as fh:
            voice = json.load(fh)
        for tid, v in (voice.get("threads") or {}).items():
            turns = v.get("items") or []
            emit = tid not in threads
            report["codexRealtimeVoiceContinuity"].append({
                "item": tid, "turns": dict(collections.Counter(t.get("role") for t in turns)),
                "threadInCodexEvents": tid in threads, "emitted": emit})
            if emit:
                for i, t in enumerate(turns):
                    items.append(dict(session=tid, native_id=None, role=t.get("role") or "meta", kind="message",
                                      text=t.get("text"), ts=None, lake_path=lake_rel(path),
                                      locator=f"threads.{tid}.items[{i}]", order=i,
                                      flags={"store": "codexRealtimeVoiceContinuity"},
                                      cj={k: x for k, x in t.items() if k not in ("role", "text")}))

    # ---- stores that are described but never emitted
    for db in ("codexMemories1.sqlite", "codexMemoriesV2.sqlite"):
        rows = sqlite_ro(db).execute("select thread_id, length(raw_memory), length(rollout_summary) from stage1_outputs").fetchall()
        report[db] = [{"threads": len(rows), "threadsInCodexEvents": sum(1 for r in rows if r[0] in threads),
                       "rawMemoryChars": sum(r[1] for r in rows), "summaryChars": sum(r[2] for r in rows),
                       "emitted": False}]
    with open(os.path.join(SNAP, "codexExternalImports.json"), encoding="utf-8") as fh:
        imports = json.load(fh).get("records") or []
    report["codexExternalImports"] = [{"records": len(imports), "importedThreadsInCodexEvents":
                                       sum(1 for r in imports if r.get("imported_thread_id") in threads), "emitted": False}]
    projects = glob.glob(os.path.join(SNAP, "codexChatgptProjects", "g-p-*"))
    report["codexChatgptProjects"] = [{"projects": len(projects), "files": sum(len(f) for p in projects
                                                                              for _, _, f in os.walk(p)), "emitted": False}]

    # ---- write
    w = EventWriter(PRODUCT)
    sessions = collections.defaultdict(list)
    for it in items:
        sessions[it["session"]].append(it)
    stats = collections.Counter()
    for sid, its in sorted(sessions.items()):
        its.sort(key=lambda x: (to_ts(x["ts"]) is None, to_ts(x["ts"]) or 0, x.get("order", 0), str(x["native_id"])))
        in_codex = sid in threads
        base = dict(client=None, host=HOST, session_id=sid, session_title=threads.get(sid), is_subagent=False)
        first = next((to_ts(x["ts"]) for x in its if to_ts(x["ts"]) is not None), None)
        w.add(event_id=eid(PRODUCT, sid, "session"), seq=0, role="meta", kind="meta", ts_utc=first,
              content_json=js({"codexThreadInCodexEvents": in_codex, "items": len(its),
                               "stores": sorted({x["flags"]["store"] for x in its})}),
              lake_path=its[0]["lake_path"], locator="session", **base)
        for seq, it in enumerate(its, 1):
            flags = {k: v for k, v in it["flags"].items() if v is not None}
            text = it["text"]
            w.add(event_id=eid(PRODUCT, sid, flags["store"], it["locator"], it["native_id"] or ""), seq=seq,
                  native_id=it["native_id"], ts_utc=to_ts(it["ts"]), role=it["role"], kind=it["kind"],
                  text=text if isinstance(text, str) and text != "" else None, content_json=js(it["cj"]),
                  source_flags=js(flags), lake_path=it["lake_path"], locator=it["locator"], **base)
            stats[f"{flags['store']}:{it['role']}/{it['kind']}"] += 1
    total = w.close()
    os.makedirs(REPORTS, exist_ok=True)
    summary = {"sessions": len(sessions), "events": total, "emittedByStore": dict(stats),
               "sessionsJoinedToCodexThreads": sum(1 for s in sessions if s in threads), "stores": report}
    with open(os.path.join(REPORTS, "codexExtrasReport.json"), "w", encoding="utf-8") as fh:
        json.dump(summary, fh, indent=1, default=str)
    print(json.dumps({k: v for k, v in summary.items() if k != "stores"}, indent=1))
    for store, rows in report.items():
        print(f"  {store}: {len(rows)} entries, emitted {sum(1 for r in rows if r.get('emitted'))}")
    return total


if __name__ == "__main__":
    main()
