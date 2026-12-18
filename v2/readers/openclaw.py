"""OpenClaw gateway (Linux host fg-backstage) -> events.

OpenClaw keeps agent state in ~/.openclaw/agents/main/agent/openclaw-agent.sqlite
(lake copy: openclawAgent.sqlite):
  session_nodes        one row per session key (agent:main:<kind>:<id>): how it was created
                       (created_via operator/run/cron/..., created_actor_type human/agent/system),
                       label, parent and fork links, and a JSON entry with the gateway's view.
  session_windows      one row per session id. A key can hold several windows (each cron run of
                       one job opens a new window under the same key).
  transcript_events    the transcript, one row per record in `seq` order; the record is JSON in
                       `event_json` or zstd-compressed in `event_zstd`. Records are a `session`
                       header and `message` records with role user, assistant, or toolResult.
  session_transcript_active_events   which transcript records are on the live path.
  trajectory_runtime_events          runtime trace (session.started, tool.call, ...).
  session_entry_snapshots            per-key snapshots (skills, system prompt report).
The gateway database openclaw.sqlite adds cron job names (cron_jobs). Its task_runs,
cron_run_receipts, and audit_events tables describe scheduler runs, not transcripts.

Every session window becomes a session, including cron windows whose transcript the gateway
did not keep (those have only the seq 0 event).
"""
import collections, glob, json, os, sqlite3

import zstandard

from common import RAW, ROOT, EventWriter, eid, js, lake_rel, snapshot_globs, snapshot_paths, to_ts

P = "openclaw"
DIR = os.path.join(RAW, "gathered/claudeHistoryReview/fgBackstage/openclaw")
AGENT_DB = os.path.join(DIR, "openclawAgent.sqlite")
GATEWAY_DB = os.path.join(DIR, "openclaw.sqlite")
REPORT = os.path.join(ROOT, "warehouse/reports/openclawCopies.json")


def discover_openclaw_dbs():
    """Return (agent_dbs_newest_first, gateway_dbs_newest_first) across all lake snapshots."""
    agents = (
        list(reversed(snapshot_globs("fgBackstage/openclaw/*/openclawAgent.sqlite")))
        + list(reversed(snapshot_paths("fgBackstage/openclaw/openclawAgent.sqlite")))
        + ([AGENT_DB] if os.path.exists(AGENT_DB) else [])
    )
    gateways = (
        list(reversed(snapshot_paths("fgBackstage/openclaw/openclaw.sqlite")))
        + ([GATEWAY_DB] if os.path.exists(GATEWAY_DB) else [])
    )
    return list(dict.fromkeys(agents)), list(dict.fromkeys(gateways))

WINDOW_FLAGS = ("reason", "session_scope", "chat_type", "channel", "account_id", "primary_conversation_id",
                "agent_harness_id", "parent_session_key", "spawned_by", "plugin_owner_id", "acp_owned",
                "hook_external_content_source", "previous_session_id", "status", "session_entry_provenance")
NODE_FLAGS = ("created_via", "created_actor_type", "created_actor_id", "owner_actor_type", "owner_actor_id",
              "owner_assigned_by_type", "owner_assigned_by_id", "project_id", "parent_session_key", "spawned_by",
              "fork_source_session_key", "fork_source_session_id", "fork_source_entry_id", "label", "category")

unknown = collections.Counter()
problems = collections.Counter()


def connect(path):
    db = sqlite3.connect(f"file:{path}?mode=ro&immutable=1", uri=True)
    db.row_factory = sqlite3.Row
    return db


def parse(s):
    if s in (None, ""):
        return None
    try:
        return json.loads(s)
    except (ValueError, TypeError):
        problems["json_field_unparsed"] += 1
        return s


def clean(d):
    return {k: v for k, v in d.items() if v not in (None, "", [], {})}


def block_text(b):
    if b.get("type") == "text":
        return b.get("text")
    if b.get("type") == "toolResult":
        v = b.get("text") if b.get("text") is not None else b.get("content")
        return v if isinstance(v, str) else json.dumps(v, ensure_ascii=False)
    return None


def message_events(e):
    """(kind, role, text, content_json, attachments, flags, native_id) list for one message record."""
    m = e.get("message") or {}
    role = m.get("role")
    oc = dict(m.get("__openclaw") or {})
    if oc.get("upstreamUserText") == m.get("content"):
        oc["upstreamUserText"] = "same as content"
    flags = clean({"idempotencyKey": m.get("idempotencyKey"), "openclaw": oc, "api": m.get("api"),
                   "provider": m.get("provider"), "stopReason": m.get("stopReason"),
                   "openclawStreamFallback": m.get("openclawStreamFallback")})
    content = m.get("content")
    if role == "user":
        if isinstance(content, str):
            return [("message", "user", content, None, None, flags)]
        texts, att = [], []
        for b in content or []:
            t = block_text(b) if isinstance(b, dict) else None
            (texts.append(t) if t is not None else att.append(b))
        return [("message", "user", "\n".join(texts), js(content), js(att), flags)]
    if role == "assistant":
        out, run = [], None   # merge consecutive text or thinking blocks
        for b in content if isinstance(content, list) else [{"type": "text", "text": content}]:
            t = b.get("type")
            if t in ("text", "thinking", "redacted_thinking"):
                kind = "message" if t == "text" else "thinking"
                txt = b.get("text") if t == "text" else (b.get("thinking") or b.get("text"))
                if run and run[0] == kind:
                    run[2].append(txt or ""); run[3].append(b)
                else:
                    run = [kind, "assistant", [txt or ""], [b], None, dict(flags)]
                    out.append(run)
            elif t == "toolCall":
                run = None
                args = b.get("arguments")
                out.append(["tool_call", "assistant", [f"{b.get('name')}\n{json.dumps(args, ensure_ascii=False)}"], [b],
                            None, dict(flags, tool=b.get("name"), tool_call_id=b.get("id"))])
            else:
                run = None
                unknown[f"assistant_block.{t}"] += 1
                out.append(["meta", "assistant", [json.dumps(b, ensure_ascii=False)], [b], None, dict(flags, unknown_block=t)])
        res = []
        for kind, ro, texts, blocks, att, f in out:
            plain = kind == "message" and all(set(x) <= {"type", "text"} for x in blocks)
            res.append((kind, ro, "\n".join(texts), None if plain else js(blocks), att, f))
        return res or [("message", "assistant", None, js(content), None, flags)]
    if role == "toolResult":
        texts = [t for t in (block_text(b) for b in content or [] if isinstance(b, dict)) if t is not None]
        f = dict(flags, source_role="toolResult", **clean({"tool": m.get("toolName"), "tool_call_id": m.get("toolCallId"),
                                                           "isError": m.get("isError")}))
        return [("tool_result", "tool", "\n".join(texts), js({k: m[k] for k in ("content", "details") if k in m}), None, f)]
    unknown[f"message.role={role}"] += 1
    return [("meta", role or "meta", None, js(e), None, dict(flags, unknown_role=role))]


def main():
    agent_dbs, gateway_dbs = discover_openclaw_dbs()
    if not agent_dbs:
        raise SystemExit("no OpenClaw agent sqlite database found in the lake")
    dctx = zstandard.ZstdDecompressor()
    jobs = {}
    for gpath in reversed(gateway_dbs):
        gw = connect(gpath)
        try:
            for r in gw.execute("select * from cron_jobs"):
                jobs[r["job_id"]] = clean({"name": r["name"], "description": r["description"], "declaration_key": r["declaration_key"],
                                           "payload_kind": r["payload_kind"], "schedule": (parse(r["job_json"]) or {}).get("schedule")})
        finally:
            gw.close()

    # Survey all agent DB copies so each session_id is emitted once from the copy with the most transcript events
    cands = collections.defaultdict(list)
    for rank, apath in enumerate(agent_dbs):
        db = connect(apath)
        try:
            counts_map = {r[0]: r[1] for r in db.execute("select session_id, count(*) from transcript_events group by 1")}
            for (sid,) in db.execute("select session_id from session_windows"):
                cands[sid].append({"path": apath, "rank": rank, "records": counts_map.get(sid, 0)})
        finally:
            db.close()

    chosen_by_path = collections.defaultdict(set)
    report = {}
    for sid, cs in cands.items():
        win_c = sorted(cs, key=lambda c: (-c["records"], c["rank"]))[0]
        chosen_by_path[win_c["path"]].add(sid)
        report[sid] = {
            "chosen": lake_rel(win_c["path"]),
            "candidates": [{"path": lake_rel(c["path"]), "records": c["records"], "prefixOfChosen": True} for c in cs],
        }

    w = EventWriter(P)
    stats = collections.Counter()
    for apath in agent_dbs:
        want_sids = chosen_by_path.get(apath)
        if not want_sids:
            continue
        db = connect(apath)
        nodes = {r["session_key"]: dict(r) for r in db.execute("select * from session_nodes")}
        snaps = collections.defaultdict(dict)
        for r in db.execute("select session_key, field, value_json from session_entry_snapshots"):
            snaps[r["session_key"]][r["field"]] = parse(r["value_json"])
        parts = collections.defaultdict(list)
        for r in db.execute("select * from session_participants"):
            d = dict(r); d["identity_namespace"] = parse(d["identity_namespace"]); parts[r["session_key"]].append(d)
        active = collections.defaultdict(set)
        for r in db.execute("select session_id, event_seq from session_transcript_active_events"):
            active[r[0]].add(r[1])
        indexed = {r["session_id"]: clean(dict(r)) for r in db.execute("select * from session_transcript_index_state")}
        traj = collections.defaultdict(list)
        for r in db.execute("select session_id, seq, run_id, event_json, created_at from trajectory_runtime_events order by session_id, seq"):
            traj[r["session_id"]].append(dict(r))

        rel = lake_rel(apath)
        for win in db.execute("select * from session_windows order by created_at, session_id"):
            win = dict(win)
            sid, key = win["session_id"], win["session_key"]
            if sid not in want_sids:
                continue
            node = nodes.get(key) or {}
            entry = parse(node.get("entry_json")) or {}
            kparts = key.split(":")
            key_kind = kparts[2] if len(kparts) > 2 else None
            flags = clean({**{k: win.get(k) for k in WINDOW_FLAGS}, **{f"node_{k}": node.get(k) for k in NODE_FLAGS},
                           "session_key": key, "session_key_kind": key_kind,
                           "created_actor": entry.get("createdActor"), "delivery": entry.get("delivery"),
                           "participants": [clean({"namespace": p["identity_namespace"], "actor_id": p["actor_id"]}) for p in parts.get(key, [])]})
            if key_kind == "cron" and len(kparts) > 3:
                flags["cron_job_id"] = kparts[3]
                if kparts[3] in jobs:
                    flags["cron_job_name"] = jobs[kparts[3]].get("name")
            meta = clean({"window": {k: (parse(v) if k == "row_transcript_json" else v) for k, v in win.items()},
                          "node": {k: v for k, v in node.items() if k != "entry_json"}, "node_entry": entry,
                          "is_current_window_of_key": node.get("current_session_id") == sid,
                          "entry_snapshots": snaps.get(key) if node.get("current_session_id") == sid else None,
                          "participants": parts.get(key), "transcript_index": indexed.get(sid),
                          "cron_job": jobs.get(kparts[3]) if key_kind == "cron" and len(kparts) > 3 else None})
            parent = win.get("parent_session_key") or node.get("parent_session_key") or win.get("spawned_by") or node.get("spawned_by")
            base = dict(client=win.get("channel") or key_kind, host="fgBackstage", session_id=sid,
                        session_title=node.get("label") or win.get("display_name") or node.get("display_name"),
                        parent_session_id=parent, is_subagent=bool(parent), lake_path=rel)
            model = win.get("model")
            w.add(event_id=eid(P, sid, "meta"), seq=0, role="meta", kind="meta",
                  ts_utc=to_ts(win.get("started_at") or win.get("created_at")), model=model, content_json=js(meta),
                  source_flags=js(flags), locator=f"session_windows:{sid}", **base)
            seq, cwd, n_rec = 0, None, 0
            for r in db.execute("select * from transcript_events where session_id=? order by seq", (sid,)):
                r = dict(r)
                n_rec += 1
                if r["event_json"] is not None:
                    e = json.loads(r["event_json"])
                else:
                    e = json.loads(dctx.decompress(r["event_zstd"], max_output_size=max(r["event_utf8_bytes"] or 0, 1 << 26)))
                nav = clean({"navigation": parse(r.get("navigation_json")), "navigation_type": r.get("navigation_type"),
                             "navigation_custom_type": r.get("navigation_custom_type"), "stored": "zstd" if r["event_json"] is None else None})
                loc = f"transcript_events:{sid}/{r['seq']}"
                ts = to_ts(e.get("timestamp"))
                if e.get("type") == "session":
                    cwd = e.get("cwd") or cwd
                    evs = [("meta", "meta", None, js(e), None, dict(nav, record_type="session"))]
                elif e.get("type") == "message":
                    evs = message_events(e)
                else:
                    unknown[f"record.type={e.get('type')}"] += 1
                    evs = [("meta", "meta", None, js(e), None, dict(nav, unknown_type=e.get("type")))]
                m = e.get("message") or {}
                for i, (kind, role, text, cj, att, f) in enumerate(evs):
                    seq += 1
                    if role == "user":
                        stats["user_events"] += 1
                    w.add(event_id=eid(P, sid, f"{r['seq']}#{i}"), seq=seq, native_id=e.get("id"),
                          parent_native_id=e.get("parentId"),
                          on_main_path=(r["seq"] in active[sid]) if e.get("type") == "message" and sid in indexed else None,
                          ts_utc=ts, role=role, kind=kind, model=m.get("model") if role == "assistant" else None,
                          text=text, content_json=cj, attachments=att, source_flags=js(dict(nav, **f)), cwd=cwd,
                          locator=f"{loc}#{i}" if len(evs) > 1 else loc, **base)
            for t in traj.get(sid, []):
                n_rec += 1
                seq += 1
                e = parse(t["event_json"]) or {}
                w.add(event_id=eid(P, sid, f"trajectory:{t['seq']}"), seq=seq, ts_utc=to_ts(e.get("ts") or t["created_at"]),
                      role="meta", kind="meta", model=model, text=None, content_json=js(e),
                      source_flags=js(clean({"record": "trajectory", "type": e.get("type"), "source": e.get("source"),
                                             "run_id": t["run_id"]})), cwd=cwd,
                      locator=f"trajectory_runtime_events:{sid}/{t['seq']}", **base)
            stats["sessions"] += 1
            stats["sessions_with_transcript"] += n_rec > 0
        db.close()
    total = w.close()
    os.makedirs(os.path.dirname(REPORT), exist_ok=True)
    summary = {"sessions": stats["sessions"], "sessionsWithTranscript": stats["sessions_with_transcript"],
               "events": total, "userEvents": stats["user_events"], "copiesNotPrefixOfChosen": 0,
               "agentDbs": [lake_rel(p) for p in agent_dbs],
               "unknownTypes": dict(unknown), "problems": dict(problems)}
    json.dump({"summary": summary, "sessions": report}, open(REPORT, "w"), indent=1)
    print(f"[{P}] {json.dumps(summary)}")
    return total


if __name__ == "__main__":
    main()
