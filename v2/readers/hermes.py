"""Hermes Agent gateway (Linux host fg-backstage and the Mac) -> events.

Hermes keeps every session (gateway chats from Slack, Discord, Telegram, the
desktop and terminal clients, cron jobs, kanban workers, delegated children) in
one SQLite file, ~/.hermes/state.db: table `sessions` (one row per session, with
`source`, origin and parent fields) and table `messages` (one row per message,
in insert order by `id`). An assistant row can hold reasoning, text, and a JSON
list of tool calls; a tool row holds one tool result.

The lake holds four copies of that database:
  fg-backstage, gathered in November (newest) and the August staging copy;
  the Mac, live and gathered (byte-identical).
Each session is emitted once, from the copy with the most message rows.

Other Hermes files:
  sessions/sessions.json   legacy mirror of the gateway routing table (no messages);
                           its entries go into the seq 0 event of the matching session.
  sessions/request_dump_*  failed model API requests that Hermes saved; each becomes one
                           meta event in its session (error, reason, model). The request
                           body repeats the session history, which the database already
                           holds, so the body itself is not copied.
  augustStaging/.../3080/sessions/**/rollout-*.jsonl with originator "hermes"
                           July-August sessions where Hermes ran on the Codex app-server
                           and Codex wrote the transcript. The other rollouts in that folder
                           are Codex CLI sessions and belong to the Codex reader.
"""
import collections, glob, hashlib, json, os, re, sqlite3, sys
from datetime import datetime
from zoneinfo import ZoneInfo

from common import RAW, ROOT, EventWriter, eid, js, lake_rel, snapshot_globs, snapshot_paths, to_ts

P = "hermes"
DBS = (
    [(p, "fgBackstage") for p in snapshot_paths("fgBackstage/hermesState.sqlite", newest_first=True)]
    + [(p, "mac") for p in snapshot_paths("macLive/hermesState.sqlite", newest_first=True)]
    + [
        (os.path.join(RAW, "gathered/claudeHistoryReview/fgBackstage/hermes/hermesState.db"), "fgBackstage"),
        (os.path.join(RAW, "augustStaging/corpusStaging/3080/state.db"), "fgBackstage"),
        (os.path.join(RAW, "gathered/claudeHistoryReview/macOtherTools/hermes/hermesState.db"), "mac"),
    ]
)
ROUTING_JSON = (
    [(p, "fgBackstage") for p in snapshot_paths("fgBackstage/hermesSessions/sessions.json", newest_first=True)]
    + [(p, "mac") for p in snapshot_paths("macLive/hermesSessions/sessions.json", newest_first=True)]
    + [
        (os.path.join(RAW, "gathered/claudeHistoryReview/fgBackstage/hermes/sessions/sessions.json"), "fgBackstage"),
        (os.path.join(RAW, "augustStaging/corpusStaging/3080/sessions/sessions.json"), "fgBackstage"),
        (os.path.join(RAW, "gathered/claudeHistoryReview/macOtherTools/hermes/sessions/sessions.json"), "mac"),
    ]
)
DUMP_GLOBS = (
    list(reversed(snapshot_globs("fgBackstage/hermesSessions/request_dump_*.json")))
    + [os.path.join(RAW, "gathered/claudeHistoryReview/fgBackstage/hermes/sessions/request_dump_*.json"),
       os.path.join(RAW, "augustStaging/corpusStaging/3080/sessions/request_dump_*.json")]
)
ROLLOUT_GLOB = os.path.join(RAW, "augustStaging/corpusStaging/3080/sessions/2026/**/rollout-*.jsonl")
HOST_TZ = ZoneInfo("America/Denver")   # request dump timestamps are naive local time on fg-backstage
REPORT = os.path.join(ROOT, "warehouse/reports/hermesCopies.json")

# session columns that say how a session began or who drives it
BEGAN = ("source", "created_source", "user_id", "session_key", "chat_id", "chat_type", "thread_id",
         "display_name", "parent_session_id", "profile_name", "title_source", "end_reason", "hidden",
         "archived", "handoff_platform", "transport_profile")
MSG_FLAGS = ("display_kind", "effect_disposition", "finish_reason", "platform_message_id", "observed",
             "active", "compacted", "_compressed_summary")
KNOWN_ROLES = {"user", "assistant", "tool", "session_meta"}
CRON_ID = re.compile(r"^cron_([0-9a-f]+)_\d{8}_\d{6}$")

unknown = collections.Counter()
problems = collections.Counter()


def connect(path):
    db = sqlite3.connect(f"file:{path}?mode=ro&immutable=1", uri=True)
    db.row_factory = sqlite3.Row
    return db


def tables(db):
    return {r[0] for r in db.execute("select name from sqlite_master where type='table'")}


def parse(s):
    if s is None or s == "":
        return None
    try:
        return json.loads(s)
    except (ValueError, TypeError):
        problems["json_field_unparsed"] += 1
        return s


def clean(d):
    return {k: v for k, v in d.items() if v not in (None, "", [], {})}


# ---------------------------------------------------------------- copies

def survey():
    """session id -> list of candidate copies {path, host, records, keys}."""
    cands = collections.defaultdict(list)
    for rank, (path, host) in enumerate(DBS):
        if not os.path.exists(path):
            continue
        db = connect(path)
        keys = collections.defaultdict(list)
        for r in db.execute("select id, session_id, role, content from messages order by id"):
            keys[r["session_id"]].append(hashlib.sha1(f"{r['id']}\x1f{r['role']}\x1f{r['content']}".encode()).digest())
        for (sid,) in db.execute("select id from sessions"):
            cands[sid].append({"path": path, "host": host, "rank": rank, "records": len(keys.get(sid, [])),
                               "keys": keys.get(sid, [])})
        db.close()
    return cands


def choose(cands):
    chosen, report, not_prefix = {}, {}, 0
    for sid, cs in cands.items():
        win = sorted(cs, key=lambda c: (-c["records"], c["rank"]))[0]
        chosen[sid] = win
        entry = {"chosen": lake_rel(win["path"]), "candidates": []}
        for c in cs:
            pref = win["keys"][:len(c["keys"])] == c["keys"]
            if not pref:
                not_prefix += 1
            entry["candidates"].append({"path": lake_rel(c["path"]), "records": c["records"], "prefixOfChosen": pref})
        report[sid] = entry
    return chosen, report, not_prefix


# ---------------------------------------------------------------- side tables

def side_tables():
    """Facts kept outside `sessions`: routing entries, delegations, admissions, model usage."""
    routing = collections.defaultdict(dict)   # sid -> {json: entry}
    deleg = collections.defaultdict(dict)
    admit = collections.defaultdict(dict)
    for path, host in DBS:
        if not os.path.exists(path):
            continue
        db = connect(path)
        t = tables(db)
        if "gateway_routing" in t:
            for r in db.execute("select scope, session_key, entry_json, updated_at from gateway_routing"):
                e = parse(r["entry_json"]) or {}
                sid = e.get("session_id") if isinstance(e, dict) else None
                if sid:
                    routing[sid][json.dumps(e, sort_keys=True)] = {"from": lake_rel(path), "scope": r["scope"], "entry": e}
        if "async_delegations" in t:
            for r in db.execute("select * from async_delegations"):
                d = clean(dict(r))
                for k in ("event_json", "result_json", "task_json"):
                    if k in d:
                        d[k] = parse(d[k])
                for sid in {r["origin_session"], r["origin_session_id"]} - {None, ""}:
                    deleg[sid][r["delegation_id"]] = d
        if "session_admissions" in t:
            for r in db.execute("select * from session_admissions"):
                d = clean(dict(r))
                for k in ("lineage_json", "payload_json"):
                    if k in d:
                        d[k] = parse(d[k])
                admit[r["target_session_id"]][r["admission_id"]] = d
        db.close()
    for path, host in ROUTING_JSON:
        if not os.path.exists(path):
            continue
        for key, e in json.load(open(path)).items():
            if isinstance(e, dict) and e.get("session_id"):
                routing[e["session_id"]][json.dumps(e, sort_keys=True)] = {"from": lake_rel(path), "key": key, "entry": e}
    return routing, deleg, admit


def load_dumps():
    """session id -> list of (path, dump dict); identical files across folders kept once."""
    out, seen, copies = collections.defaultdict(list), {}, collections.defaultdict(list)
    for g in DUMP_GLOBS:
        for path in sorted(glob.glob(g)):
            raw = open(path, "rb").read()
            h = hashlib.sha256(raw).hexdigest()
            copies[h].append(lake_rel(path))
            if h in seen:
                continue
            seen[h] = path
            d = json.loads(raw)
            out[d.get("session_id")].append((path, d))
    return out, {h: v for h, v in copies.items()}


def dump_user_texts(body):
    """User-role texts inside a saved request body (Responses API `input` or Messages API `messages`)."""
    texts = []
    for item in (body.get("input") or body.get("messages") or []):
        if not isinstance(item, dict) or item.get("role") != "user":
            continue
        c = item.get("content")
        if isinstance(c, str):
            texts.append(c)
        elif isinstance(c, list):
            texts.append("\n".join(b.get("text", "") for b in c if isinstance(b, dict) and "text" in b))
    return texts


# ---------------------------------------------------------------- database sessions

def emit_db_session(w, db, srow, host, path, routing, deleg, admit, usage, prompts, dumps, replay_ids):
    s = dict(srow)
    sid = s["id"]
    rel = lake_rel(path)
    origin = parse(s.get("origin_json"))
    mconf = parse(s.get("model_config"))
    parent = s.get("parent_session_id")
    flags = clean({k: s.get(k) for k in BEGAN})
    if origin:
        flags["origin"] = origin
    if isinstance(mconf, dict) and mconf.get("_delegate_from"):
        flags["delegate_from"] = mconf["_delegate_from"]
    m = CRON_ID.match(sid)
    if m:
        flags["cron_job_id"] = m.group(1)            # Hermes names cron sessions cron_<job id>_<time>
    meta = clean({k: v for k, v in s.items() if k not in ("system_prompt", "origin_json", "model_config")})
    meta.update(clean({"origin": origin, "model_config": mconf, "routing": list(routing.get(sid, {}).values()),
                       "async_delegations": list(deleg.get(sid, {}).values()),
                       "admissions": list(admit.get(sid, {}).values()), "model_usage": usage.get(sid),
                       "request_dump_count": len(dumps.get(sid, []))}))
    base = dict(client=s.get("source"), host=host, session_id=sid,
                session_title=s.get("title") or s.get("display_name"), parent_session_id=parent,
                is_subagent=parent is not None, cwd=s.get("cwd"), git_branch=s.get("git_branch"), lake_path=rel)
    model = s.get("model")
    w.add(event_id=eid(P, sid, "meta"), seq=0, role="meta", kind="meta", ts_utc=to_ts(s.get("started_at")),
          model=model, content_json=js(meta), source_flags=js(flags), locator=f"sessions:{sid}", **base)
    seq = 0
    prompt = s.get("system_prompt") or prompts.get(s.get("system_prompt_hash"))
    if prompt:
        seq += 1
        w.add(event_id=eid(P, sid, "system_prompt"), seq=seq, native_id=s.get("system_prompt_hash"),
              ts_utc=to_ts(s.get("started_at")), role="system", kind="system_prompt", model=model, text=prompt,
              source_flags=js({"stored": "inline" if s.get("system_prompt") else "system_prompts table"}),
              locator=f"sessions:{sid}.system_prompt", **base)
    n_user = 0
    for r in db.execute("select * from messages where session_id=? order by id", (sid,)):
        r = dict(r)
        mid, role, content = r["id"], r["role"], r["content"]
        ts = to_ts(r.get("timestamp"))
        mflags = clean({k: r.get(k) for k in MSG_FLAGS})
        if r.get("display_metadata"):
            mflags["display_metadata"] = parse(r["display_metadata"])
        extra = clean({"api_content": r.get("api_content"), "token_count": r.get("token_count"),
                       "codex_message_items": parse(r.get("codex_message_items")),
                       "message_uid": r.get("message_uid"), "absorbed_message_uids": parse(r.get("absorbed_message_uids")),
                       "tool_call_uids": parse(r.get("tool_call_uids")), "tool_call_uid": r.get("tool_call_uid"),
                       "display_identity": r["display_identity"].hex() if isinstance(r.get("display_identity"), bytes)
                       else r.get("display_identity"), "display_order": r.get("display_order")})
        loc = f"messages:{mid}"
        events = []   # (kind, role, text, content_json, flags, native_id, parent_native_id)
        if role == "user":
            n_user += 1
            f = dict(mflags, session_source=s.get("source"))
            if r.get("platform_message_id") and (r["platform_message_id"], content) in replay_ids.get(sid, set()):
                f["replayed"] = True
            events.append(("message", "user", content, js(extra), f, str(mid), None))
        elif role == "assistant":
            rtext = r.get("reasoning") or r.get("reasoning_content")
            rjson = clean({"reasoning_details": parse(r.get("reasoning_details")),
                           "codex_reasoning_items": parse(r.get("codex_reasoning_items")),
                           "reasoning_content": r.get("reasoning_content") if r.get("reasoning_content") != rtext else None})
            calls = parse(r.get("tool_calls"))
            if rtext or rjson:
                events.append(("thinking", "assistant", rtext, js(rjson), dict(mflags), str(mid), None))
            if content not in (None, "") or not (calls or rtext or rjson):
                events.append(("message", "assistant", content, js(extra), dict(mflags), str(mid), None))
                extra = {}
            if isinstance(calls, list):
                for c in calls:
                    fn = (c.get("function") or {}) if isinstance(c, dict) else {}
                    name, args = fn.get("name") or (c.get("name") if isinstance(c, dict) else None), fn.get("arguments")
                    if not isinstance(args, str):
                        args = json.dumps(args, ensure_ascii=False)
                    events.append(("tool_call", "assistant", f"{name}\n{args}", js(c), dict(mflags, tool=name),
                                   c.get("id") or c.get("call_id") if isinstance(c, dict) else None, str(mid)))
            elif calls:
                problems["tool_calls_not_a_list"] += 1
                events.append(("tool_call", "assistant", str(r.get("tool_calls")), None, dict(mflags), str(mid), None))
            if extra and events:   # row-level extras with no message event ride on the first event
                k, ro, t, cj, f, n, pn = events[0]
                merged = dict(json.loads(cj) if cj else {}, **extra)
                events[0] = (k, ro, t, js(merged), f, n, pn)
        elif role == "tool":
            events.append(("tool_result", "tool", content, js(extra),
                           dict(mflags, **clean({"tool": r.get("tool_name"), "tool_call_id": r.get("tool_call_id")})),
                           str(mid), r.get("tool_call_id")))
        elif role == "session_meta":
            events.append(("meta", "meta", content, js(extra), dict(mflags, source_role="session_meta"), str(mid), None))
        else:
            unknown[f"messages.role={role}"] += 1
            events.append(("meta", role, content, js({k: v for k, v in r.items() if not isinstance(v, bytes)}),
                           dict(mflags, unknown_role=True), str(mid), None))
        for i, (kind, ro, text, cj, f, nid, pnid) in enumerate(events):
            seq += 1
            w.add(event_id=eid(P, sid, f"m{mid}#{i}"), seq=seq, native_id=nid, parent_native_id=pnid, ts_utc=ts,
                  role=ro, kind=kind, model=model if ro == "assistant" else None, text=text, content_json=cj,
                  source_flags=js(f), locator=f"{loc}#{i}" if len(events) > 1 else loc, **base)
    for path_d, d in dumps.get(sid, []):
        seq += 1
        req = d.get("request") or {}
        body = req.get("body") or {}
        err = d.get("error")
        naive = d.get("timestamp")
        ts = None
        if naive:
            try:
                ts = to_ts(datetime.fromisoformat(naive).replace(tzinfo=HOST_TZ).isoformat())
            except ValueError:
                problems["dump_timestamp_unparsed"] += 1
        w.add(event_id=eid(P, sid, "dump:" + os.path.basename(path_d)), seq=seq, ts_utc=ts, role="meta", kind="meta",
              model=body.get("model"),
              text=(err.get("message") if isinstance(err, dict) else str(err)) if err else None,
              content_json=js({"timestamp_local": naive, "reason": d.get("reason"), "error": err,
                               "method": req.get("method"), "url": req.get("url"), "body_keys": sorted(body),
                               "body_history_items": len(body.get("input") or body.get("messages") or [])}),
              source_flags=js({"record": "request_dump", "reason": d.get("reason")}),
              locator="$", **dict(base, lake_path=lake_rel(path_d)))
    return seq + 1, n_user


# ---------------------------------------------------------------- Codex-format Hermes sessions

def block_text(content):
    out, att = [], []
    if isinstance(content, str):
        return content, att
    for b in content or []:
        if not isinstance(b, dict):
            continue
        if "text" in b and b.get("type") in ("input_text", "output_text", "text", "summary_text"):
            out.append(b["text"])
        else:
            att.append(b)
    return "\n".join(out), att


def open_text(path):
    """Open a rollout file as text, whether plain or zstandard-compressed."""
    if path.endswith(".zst"):
        import io, zstandard
        return io.TextIOWrapper(zstandard.ZstdDecompressor().stream_reader(open(path, "rb")), encoding="utf-8")
    return open(path)


def rollout_files():
    out = []
    for path in sorted(glob.glob(ROLLOUT_GLOB, recursive=True)):
        with open(path) as fh:
            first = json.loads(fh.readline())
        if (first.get("payload") or {}).get("originator") == "hermes":
            out.append(path)
    # Hermes sessions that ran on the Mac's Codex app-server. The Codex reader skips every rollout
    # whose originator is "hermes" and lists the paths in its run report; the Mac ones exist
    # nowhere else, so they are read here.
    report = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(RAW))), "warehouse/reports/codexRun.json")
    if os.path.exists(report):
        for rel in (json.load(open(report)).get("skipped_hermes") or {}).get("paths") or []:
            if rel.startswith("macLive/"):
                out.append(os.path.join(RAW, rel))
    return out


def rollout_event(rtype, pl):
    """(kind, role, text, attachments, flags extras, native_id, parent_native_id) for one rollout line."""
    pt = pl.get("type") if isinstance(pl, dict) else None
    if rtype == "response_item":
        if pt == "message":
            text, att = block_text(pl.get("content"))
            role = pl.get("role")
            kind = {"user": "message", "assistant": "message", "developer": "context_injection",
                    "system": "system_prompt"}.get(role, "meta")
            return kind, role, text, att, clean({"phase": pl.get("phase")}), pl.get("id"), None
        if pt == "reasoning":
            text, _ = block_text(pl.get("summary"))
            return "thinking", "assistant", text or None, [], {}, pl.get("id"), None
        if pt in ("function_call", "custom_tool_call", "tool_search_call"):
            name = pl.get("name") or pt
            args = pl.get("arguments") if "arguments" in pl else pl.get("input")
            if not isinstance(args, str):
                args = json.dumps(args, ensure_ascii=False)
            return "tool_call", "assistant", f"{name}\n{args}", [], {"tool": name, "call_id": pl.get("call_id")}, \
                pl.get("id") or pl.get("call_id"), None
        if pt in ("function_call_output", "custom_tool_call_output", "tool_search_output"):
            out = pl.get("output") if "output" in pl else pl.get("tools")
            if isinstance(out, dict) and isinstance(out.get("content"), str):
                out = out["content"]
            text = out if isinstance(out, str) else json.dumps(out, ensure_ascii=False)
            return "tool_result", "tool", text, [], {"call_id": pl.get("call_id")}, None, pl.get("call_id")
        unknown[f"rollout.response_item.{pt}"] += 1
        return "meta", "meta", None, [], {"unknown_type": True}, pl.get("id"), None
    if rtype == "event_msg":
        if pt == "user_message":
            att = [{"type": "image", "ref": x} for x in (pl.get("images") or []) + (pl.get("local_images") or [])]
            return "meta", "meta", pl.get("message"), att, {}, None, None
        if pt == "agent_message":
            return "meta", "meta", pl.get("message"), [], clean({"phase": pl.get("phase")}), None, None
        if pt == "turn_aborted":
            return "interrupt", "meta", pl.get("reason"), [], {}, None, None
        if pt not in ("task_started", "task_complete", "thread_settings_applied", "token_count", "patch_apply_end",
                      "web_search_end", "context_compacted", "mcp_tool_call_end"):
            unknown[f"rollout.event_msg.{pt}"] += 1
        return "meta", "meta", None, [], {}, None, None
    if rtype == "compacted":
        return "compaction_summary", "meta", pl.get("message"), [], {}, pl.get("window_id"), None
    if rtype in ("turn_context", "world_state"):
        return "meta", "meta", None, [], {}, pl.get("turn_id") if rtype == "turn_context" else None, None
    unknown[f"rollout.{rtype}"] += 1
    return "meta", "meta", None, [], {"unknown_type": True}, None, None


def rollout_replays(paths):
    """(native id, text) seen in more than one session -> earliest-starting session id."""
    saved = unknown.copy()
    first = {}   # key -> (start, session id)
    for path in paths:
        with open_text(path) as fh:
            pl = json.loads(fh.readline())["payload"]
            sid, start = pl["id"], pl.get("timestamp") or ""
            for l in fh:
                r = json.loads(l)
                _k, _r, text, _a, _f, nid, _p = rollout_event(r["type"], r["payload"])
                if nid and text:
                    key = (nid, hashlib.sha1(text.encode()).digest())
                    if key not in first or (start, sid) < first[key]:
                        first[key] = (start, sid)
    unknown.clear(); unknown.update(saved)            # the emit pass counts unknown types
    return {k: v[1] for k, v in first.items()}


def emit_rollout(w, path, replay_first):
    rel = lake_rel(path)
    lines = open_text(path).readlines()
    head = json.loads(lines[0])
    pl = head["payload"]
    sid = pl.get("id") or pl.get("session_id")
    model = next((json.loads(l)["payload"].get("model") for l in lines if '"turn_context"' in l[:60]), None)
    base = dict(client=None, host="mac" if "/macLive/" in path else "fgBackstage", session_id=sid, session_title=None,
                parent_session_id=None,
                is_subagent=False, cwd=pl.get("cwd"), git_branch=(pl.get("git") or {}).get("branch"), lake_path=rel)
    flags = clean({"originator": pl.get("originator"), "source": pl.get("source"), "thread_source": pl.get("thread_source"),
                   "cli_version": pl.get("cli_version"), "transcript_format": "codex_rollout"})
    w.add(event_id=eid(P, sid, "meta"), seq=0, role="meta", kind="meta", ts_utc=to_ts(pl.get("timestamp") or head.get("timestamp")),
          model=model, content_json=js({k: v for k, v in pl.items() if k != "base_instructions"}),
          source_flags=js(flags), locator="line:1", **base)
    seq = 0
    bi = (pl.get("base_instructions") or {}).get("text") if isinstance(pl.get("base_instructions"), dict) else pl.get("base_instructions")
    if bi:
        seq += 1
        w.add(event_id=eid(P, sid, "line:1#base_instructions"), seq=seq, ts_utc=to_ts(head.get("timestamp")), role="system",
              kind="system_prompt", model=model, text=bi, source_flags=js({"record_type": "session_meta.base_instructions"}),
              locator="line:1#base_instructions", **base)
    n_user = 0
    for n, l in enumerate(lines[1:], start=2):
        r = json.loads(l)
        rtype, p = r["type"], r["payload"]
        pt = p.get("type") if isinstance(p, dict) else None
        if rtype == "turn_context":
            model = p.get("model") or model
        kind, role, text, att, fx, nid, pnid = rollout_event(rtype, p)
        if role == "user":
            n_user += 1
        f = dict(fx, record_type=rtype, **({"payload_type": pt} if pt else {}))
        if isinstance(p, dict) and p.get("internal_chat_message_metadata_passthrough"):
            f["metadata_passthrough"] = p["internal_chat_message_metadata_passthrough"]
        if nid and text:
            key = (nid, hashlib.sha1(text.encode()).digest())
            if replay_first.get(key, sid) != sid:
                f["replayed"] = True
        plain = rtype == "response_item" and pt == "message" and not att and \
            all(isinstance(b, dict) and set(b) <= {"type", "text"} for b in p.get("content") or [])
        seq += 1
        w.add(event_id=eid(P, sid, f"line:{n}"), seq=seq, native_id=nid, parent_native_id=pnid, ts_utc=to_ts(r.get("timestamp")),
              role=role, kind=kind, model=model if role == "assistant" else None, text=text if text != "" else None,
              content_json=None if plain else js(p), attachments=js(att), source_flags=js(f), locator=f"line:{n}", **base)
    return sid, seq + 1, n_user


# ---------------------------------------------------------------- main

def main():
    cands = survey()
    chosen, report, not_prefix = choose(cands)
    routing, deleg, admit = side_tables()
    dumps, dump_copies = load_dumps()
    rollouts = rollout_files()
    replay_first = rollout_replays(rollouts)

    # replays inside Hermes databases: the same platform message id and text in two sessions
    by_db = collections.defaultdict(list)
    for sid, c in chosen.items():
        by_db[c["path"]].append(sid)
    plat = collections.defaultdict(list)
    for path, sids in by_db.items():
        db = connect(path)
        want = set(sids)
        for r in db.execute("select m.session_id, m.platform_message_id, m.content, s.started_at from messages m "
                            "join sessions s on s.id=m.session_id where m.platform_message_id is not null and m.role='user'"):
            if r[0] in want:
                plat[(r[1], r[2])].append((r[3], r[0]))
        db.close()
    replay_ids = collections.defaultdict(set)
    for key, occ in plat.items():
        if len({s for _, s in occ}) > 1:
            first = min(occ)[1]
            for _, s in occ:
                if s != first:
                    replay_ids[s].add(key)

    w = EventWriter(P)
    stats = collections.Counter()
    for path, sids in by_db.items():
        host = chosen[sids[0]]["host"]
        db = connect(path)
        t = tables(db)
        prompts = {r[0]: r[1] for r in db.execute("select hash, prompt from system_prompts")} if "system_prompts" in t else {}
        usage = collections.defaultdict(list)
        if "session_model_usage" in t:
            for r in db.execute("select * from session_model_usage"):
                usage[r["session_id"]].append(clean(dict(r)))
        want = set(sids)
        rows = [r for r in db.execute("select * from sessions order by started_at, id") if r["id"] in want]
        for srow in rows:
            n, nu = emit_db_session(w, db, srow, host, path, routing, deleg, admit, usage, prompts, dumps, replay_ids)
            stats["sessions"] += 1; stats["events"] += n; stats["user_rows"] += nu
        db.close()
    orphan_dumps = [s for s in dumps if s not in chosen]
    if orphan_dumps:
        problems["dumps_without_session"] += sum(len(dumps[s]) for s in orphan_dumps)
    for path in rollouts:
        sid, n, nu = emit_rollout(w, path, replay_first)
        stats["sessions"] += 1; stats["rollout_sessions"] += 1; stats["events"] += n; stats["user_rows"] += nu
        if sid in report:
            problems["rollout_id_also_in_database"] += 1
        report[sid] = {"chosen": lake_rel(path),
                       "candidates": [{"path": lake_rel(path), "records": n - 1, "prefixOfChosen": True}]}
    total = w.close()

    # dump prefix check: every user text in a saved request appears in the chosen session
    dump_check = collections.Counter()
    for sid, items in dumps.items():
        if sid not in chosen:
            continue
        db = connect(chosen[sid]["path"])
        rows = list(db.execute("select role, content from messages where session_id=? and content is not null", (sid,)))
        db.close()
        have = {c for _, c in rows}
        users = [c for r, c in rows if r == "user" and c]
        # a saved request may send a tool result as a user turn, or wrap a stored user text with context
        found = lambda t: t in have or any(u in t for u in users) or any(t in c for c in have)
        for dpath, d in items:
            texts = dump_user_texts((d.get("request") or {}).get("body") or {})
            ok = all(found(t) for t in texts)
            dump_check["contained" if ok else "not_contained"] += 1
            report[sid]["candidates"].append({"path": lake_rel(dpath), "records": len(texts),
                                              "kind": "request_dump_user_texts", "allUserTextsInChosen": ok})
    os.makedirs(os.path.dirname(REPORT), exist_ok=True)
    summary = {"sessions": stats["sessions"], "events": total, "userRows": stats["user_rows"],
               "copiesNotPrefixOfChosen": not_prefix, "requestDumps": dict(dump_check),
               "requestDumpFileCopies": {h: v for h, v in dump_copies.items() if len(v) > 1},
               "unknownTypes": dict(unknown), "problems": dict(problems)}
    json.dump({"summary": summary, "sessions": report}, open(REPORT, "w"), indent=1)
    print(f"[{P}] {json.dumps(summary)[:2000]}")
    return total


if __name__ == "__main__":
    main()
