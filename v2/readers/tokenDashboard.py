"""Prompts that survive only in the token-dashboard database -> events (product `tokenDashboard`).

Raw shape: `archives/agentCleanup20261011SessionHistory/token-dashboard.db`, the SQLite database of
a local usage dashboard. The dashboard scanned `~/.claude/projects/**/*.jsonl` from April to
October 2026 and stored one row per record in `messages`: ids, session, project, `type`, token
counts, and, for user records that hold text, the text itself in `prompt_text`. Claude Code later
deleted most of those session files, so for about 2,000 sessions this table is the only copy of
the prompts. For records that also exist in the lake, `prompt_text` equals the `claudeCode` event
text (3,759 of 3,760 compared).

What is emitted
- A `messages` row with `prompt_text` whose `uuid` is not a `native_id` in the `claudeCode`,
  `cowork`, or `claudeCodeCloud` events -> user/message (user/interrupt when the text is exactly the
  harness sentinel "[Request interrupted by user...]"). The reader reads those events to decide,
  so run it after `claudeCode.py`.
- Rows without text (assistant, attachment, system, and tool-result records: token counts and tool
  names only) are not emitted. Their counts per session are in the session event.
- The Codex side of the database holds usage rows only, except for one session with text in
  `codex_events` whose rollout is not in the `codex` events. Its rows are emitted with the store's
  own type as role (`reasoning` -> assistant/thinking).

Limits a reader of the table should know
- Only prompt text survives. No assistant text, no tool results.
- The dashboard kept no `isMeta` or `isCompactSummary` flag. Among the rows that also exist in the
  lake, about one third are records the app inserted (skill text, command notes). The same share
  should be expected here, labelled `message`.
- Flags copied from the row use the `claudeCode` names: `entrypoint`, `isSidechain`, `agentId`,
  `promptId`. `sessionInLakeEvents` says the session has events in the lake but this record does
  not; `textInLakeUnderOtherId` says the same text exists in a lake user event with another id.

Sessions: `session_id` is the Claude Code session id. Sidechain rows (a subagent's log) become a
session `<session id>/agent-<agent id>` with `is_subagent=true` and `parent_session_id`.
"""
import collections, json, os, re, sqlite3

import duckdb

from common import EVENTS_DIR, ROOT, EventWriter, eid, js, lake_rel, to_ts

PRODUCT = "tokenDashboard"
DB = os.path.join(ROOT, "lake/raw/20261110c/archives/agentCleanup20261011SessionHistory/token-dashboard.db")
REPORTS = os.path.join(ROOT, "warehouse/reports")
INTERRUPT_RE = re.compile(r"^\[Request interrupted by user[^\]\n]*\]$")
CLIENTS = {"claude-desktop": "desktop", "local-agent": "desktop", "cli": "cli"}


def client_of(entrypoint):
    return CLIENTS.get(entrypoint, "sdk" if entrypoint and entrypoint.startswith("sdk") else None)


def main():
    lake = duckdb.connect()
    family = [f"{EVENTS_DIR}/product={p}/*.parquet" for p in ("claudeCode", "cowork", "claudeCodeCloud")
              if os.path.isdir(f"{EVENTS_DIR}/product={p}")]
    lake.execute("create temp table ev as select session_id, native_id, role, text from read_parquet(?, union_by_name=true)",
                 [family])
    known_ids = {r[0] for r in lake.execute("select distinct native_id from ev where native_id is not null").fetchall()}
    known_sessions = {r[0] for r in lake.execute("select distinct split_part(session_id, '/', 1) from ev").fetchall()}
    known_text = {r[0] for r in lake.execute("select distinct md5(text) from ev where role = 'user' and text is not null").fetchall()}
    codex_sessions = {r[0] for r in lake.execute(
        f"select distinct session_id from read_parquet('{EVENTS_DIR}/product=codex/*.parquet')").fetchall()}

    con = sqlite3.connect(f"file:{DB}?mode=ro&immutable=1", uri=True)
    con.row_factory = sqlite3.Row
    rel = lake_rel(DB)
    md5 = lambda s: lake.execute("select md5(?)", [s]).fetchone()[0]

    # per session (and subagent): what the dashboard saw
    seen = collections.defaultdict(lambda: dict(types=collections.Counter(), first=None, last=None,
                                                models=collections.Counter()))
    for r in con.execute("""select session_id, is_sidechain, agent_id, type, model, count(*) n, min(timestamp) t0,
                                   max(timestamp) t1 from messages group by 1, 2, 3, 4, 5"""):
        s = seen[(r["session_id"], r["agent_id"] if r["is_sidechain"] else None)]
        s["types"][r["type"]] += r["n"]
        s["first"] = min(x for x in (s["first"], r["t0"]) if x)
        s["last"] = max(x for x in (s["last"], r["t1"]) if x)
        if r["model"]:
            s["models"][r["model"]] += r["n"]
    scanned = {}
    for (path,) in con.execute("select path from files"):
        scanned[os.path.basename(path)[:-6] if path.endswith(".jsonl") else path] = path

    groups, stats = collections.defaultdict(list), collections.Counter()
    for r in con.execute("select rowid, * from messages where prompt_text is not null order by timestamp, rowid"):
        stats["promptRows"] += 1
        if r["uuid"] in known_ids:
            stats["alreadyInLakeById"] += 1
            continue
        groups[(r["session_id"], r["agent_id"] if r["is_sidechain"] else None)].append(r)

    w = EventWriter(PRODUCT)
    for (session, agent), rows in sorted(groups.items(), key=lambda kv: (kv[0][0], kv[0][1] or "")):
        sid = f"{session}/agent-{agent}" if agent else session
        s = seen[(session, agent)]
        first = rows[0]
        in_lake = session in known_sessions
        entry = collections.Counter(r["entrypoint"] for r in rows if r["entrypoint"])
        base = dict(client=client_of(entry.most_common(1)[0][0]) if entry else None, host="mac", session_id=sid,
                    parent_session_id=session if agent else None, is_subagent=bool(agent), lake_path=rel)
        info = {"sessionId": session, "agentId": agent, "projectSlug": first["project_slug"],
                "firstTs": s["first"], "lastTs": s["last"], "dashboardRowsByType": dict(s["types"]),
                "models": dict(s["models"]), "ccVersions": sorted({r["cc_version"] for r in rows if r["cc_version"]}),
                "entrypoints": dict(entry), "promptRowsEmitted": len(rows), "sessionInLakeEvents": in_lake,
                "scannedFile": scanned.get(f"agent-{agent}" if agent else session), "harness": "claudeCode"}
        w.add(event_id=eid(PRODUCT, sid, "session"), seq=0, role="meta", kind="meta", ts_utc=to_ts(s["first"]),
              model=s["models"].most_common(1)[0][0] if s["models"] else None, content_json=js(info),
              cwd=first["cwd"], git_branch=first["git_branch"], locator=f"messages.session_id={session}", **base)
        stats["sessions"] += 1
        stats["subagentSessions" if agent else "mainSessions"] += 1
        stats["sessionsAlsoInLake" if in_lake else "sessionsNotInLake"] += 1
        for seq, r in enumerate(rows, 1):
            text = r["prompt_text"]
            flags = {"store": "tokenDashboard", "harness": "claudeCode", "type": r["type"], "entrypoint": r["entrypoint"],
                     "isSidechain": bool(r["is_sidechain"]) or None, "agentId": r["agent_id"], "promptId": r["prompt_id"],
                     "sessionInLakeEvents": in_lake or None,
                     "textInLakeUnderOtherId": (md5(text) in known_text) or None}
            kind = "interrupt" if INTERRUPT_RE.match(text) else "message"
            stats[f"user/{kind}"] += 1
            stats["textInLakeUnderOtherId"] += bool(flags["textInLakeUnderOtherId"])
            stats["chars"] += len(text)
            w.add(event_id=eid(PRODUCT, sid, r["uuid"]), seq=seq, native_id=r["uuid"], parent_native_id=r["parent_uuid"],
                  ts_utc=to_ts(r["timestamp"]), role="user", kind=kind, text=text if text != "" else None,
                  content_json=js({"cc_version": r["cc_version"], "prompt_chars": r["prompt_chars"]}),
                  source_flags=js({k: v for k, v in flags.items() if v is not None}), cwd=r["cwd"],
                  git_branch=r["git_branch"], locator=f"messages.uuid={r['uuid']}", **base)

    # Codex sessions with text that have no rollout in the `codex` events
    by_session = collections.defaultdict(list)
    for r in con.execute("select * from codex_events where text is not null and length(text) > 0 order by session_id, event_index"):
        if r["session_id"] not in codex_sessions:
            by_session[r["session_id"]].append(r)
    placeholders = sum(1 for (sid,) in con.execute("select distinct session_id from codex_prompts")
                       if sid not in codex_sessions and sid not in by_session)
    for sid, rows in sorted(by_session.items()):
        first = rows[0]
        base = dict(client=None, host="mac", session_id=sid, is_subagent=False, lake_path=rel, cwd=first["cwd"],
                    git_branch=first["git_branch"])
        w.add(event_id=eid(PRODUCT, sid, "session"), seq=0, role="meta", kind="meta", ts_utc=to_ts(first["timestamp"]),
              model=first["model"], content_json=js({"sessionId": sid, "harness": "codex", "provider": first["provider"],
                                                     "scannedFile": first["source_path"], "textRowsEmitted": len(rows)}),
              locator=f"codex_events.session_id={sid}", **base)
        stats["codexSessions"] += 1
        for seq, r in enumerate(rows, 1):
            role, kind = (("assistant", "thinking") if r["type"] == "reasoning" else
                          (r["type"], "message") if r["type"] in ("user", "assistant") else ("meta", "meta"))
            flags = {"store": "tokenDashboard", "harness": "codex", "type": r["type"], "phase": r["phase"]}
            w.add(event_id=eid(PRODUCT, sid, r["event_id"]), seq=seq, native_id=r["event_id"], ts_utc=to_ts(r["timestamp"]),
                  role=role, kind=kind, model=r["model"] if role == "assistant" else None, text=r["text"],
                  source_flags=js({k: v for k, v in flags.items() if v is not None}),
                  locator=f"codex_events.event_id={r['event_id']}", **base)
            stats[f"codex:{role}/{kind}"] += 1
    total = w.close()
    summary = dict(stats, events=total, codexSessionsWithOnlyAUsagePlaceholder=placeholders,
                   dashboardSessions=len({k[0] for k in seen}),
                   dashboardSessionsNotInLake=len({k[0] for k in seen} - known_sessions))
    os.makedirs(REPORTS, exist_ok=True)
    with open(os.path.join(REPORTS, "tokenDashboardReport.json"), "w", encoding="utf-8") as fh:
        json.dump(summary, fh, indent=1)
    print(json.dumps(summary, indent=1))
    return total


if __name__ == "__main__":
    main()
