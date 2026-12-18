"""Reader for the July 2026 corpus database (`.agents/gym/ledger.db`).

The database sits inside `agents-home.tar.zst` in the lake. An earlier project built it on
2026-07-15 to 2026-07-17 from the session logs that existed then. Claude Code has since deleted
most of those logs, so for about 1,060 sessions this database is the only place that still holds
the model's replies.

What the database kept, and what it did not:
  - kept: each message's role, time, model, text blocks, and tool-result text
  - kept: the name of each tool the model called
  - not kept: tool-call arguments, thinking blocks, and Claude Code's own record flags
  - changed: its importer replaced text that looked like a credential (`scrubbed_count` > 0)

This reader emits:
  product `gymLedger`        every Claude Code session in the database (the build marks the ones
                             whose log is still in the lake as copies)
  product `savedTranscript`  two hand-saved conversation archives the database imported from a
                             backup drive (the original JSON files are not in the lake)

ChatGPT, claude.ai, and Codex sessions in the database are skipped: the lake holds the raw export
or log for each of them (3,018 of 3,018 checked on 2026-11-10).

Run: uv run python readers/gymLedger.py
"""
import json, os, re, shutil, sqlite3, sys, tarfile, tempfile

import zstandard

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from common import RAW, ROOT, EventWriter, eid, js, lake_rel, to_ts

TAR = os.path.join(RAW, "augustStaging/corpusStaging/x10/AgentOps-2026-08-19/agents-home.tar.zst")
MEMBER = ".agents/gym/ledger.db"
CONTENT_INDEX_RE = re.compile(r"content\[(\d+)\]")


def extract_db(dest_dir):
    """Copy ledger.db out of the archive. SQLite needs a real file to open."""
    out = os.path.join(dest_dir, "ledger.db")
    with open(TAR, "rb") as fh:
        stream = zstandard.ZstdDecompressor().stream_reader(fh)
        with tarfile.open(fileobj=stream, mode="r|") as tar:
            for member in tar:
                if member.name.lstrip("./") == MEMBER.lstrip("./"):
                    with tar.extractfile(member) as src, open(out, "wb") as dst:
                        shutil.copyfileobj(src, dst, 16 * 1024 * 1024)
                    return out
    raise FileNotFoundError(f"{MEMBER} not found inside {TAR}")


def content_index(locator, fallback):
    m = CONTENT_INDEX_RE.search(locator or "")
    return int(m.group(1)) if m else fallback


def main():
    tmp = tempfile.mkdtemp(prefix="gymLedger-", dir=os.path.join(ROOT, "warehouse"))
    try:
        db_path = extract_db(tmp)
        db = sqlite3.connect(f"file:{db_path}?mode=ro&immutable=1", uri=True)
        db.row_factory = sqlite3.Row
        lake_path = lake_rel(TAR) + "::" + MEMBER
        stats = emit(db, lake_path)
        db.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    report = os.path.join(ROOT, "warehouse/reports/gymLedgerChecks.json")
    with open(report, "w") as fh:
        json.dump(stats, fh, indent=1)
    print(json.dumps(stats, indent=1))


def emit(db, lake_path):
    stats = {"skippedSessionsByProvider": {}, "claudeCode": {}, "archives": {}}
    for prov, n in db.execute("select provider, count(*) from corpus_sessions group by 1"):
        if prov not in ("claude_code", "x10_archive"):
            stats["skippedSessionsByProvider"][prov] = n

    # The file each message came from. A message from a `subagents/agent-*.jsonl` file belongs to
    # a subagent run, which this reader emits as its own session.
    source_of = {}
    for mid, path in db.execute("""
            select ms.message_id, min(s.path) from corpus_message_sources ms
            join corpus_sources s on s.id = ms.source_id
            join corpus_messages m on m.id = ms.message_id
            where m.provider = 'claude_code' group by 1"""):
        source_of[mid] = path

    blocks, tools = {}, {}
    for r in db.execute("""select b.message_id, b.seq, b.kind, b.text, b.raw_locator, b.scrubbed_count
                           from corpus_content_blocks b join corpus_messages m on m.id = b.message_id
                           where m.provider in ('claude_code', 'x10_archive') order by b.message_id, b.seq"""):
        blocks.setdefault(r["message_id"], []).append(r)
    for r in db.execute("""select t.message_id, t.seq, t.tool_name, t.event_kind, t.raw_locator, t.metadata_json
                           from corpus_tool_events t join corpus_messages m on m.id = t.message_id
                           where m.provider = 'claude_code' and t.event_kind = 'tool_use'
                           order by t.message_id, t.seq"""):
        tools.setdefault(r["message_id"], []).append(r)

    w = EventWriter("gymLedger")
    wa = EventWriter("savedTranscript", name="gymLedgerArchives")
    c = stats["claudeCode"]
    c.update(sessions=0, subagentSessions=0, messages=0, events=0, userTextBlocks=0, userTextChars=0,
             assistantTextBlocks=0, toolResults=0, toolCalls=0, scrubbedBlocks=0, messagesWithNoContent=0)
    a = stats["archives"]
    a.update(sessions=0, events=0)

    for s in db.execute("""select id, provider, external_id, title, project_dir, model, started_ts, ended_ts,
                                  duplicate_of, metadata_json
                           from corpus_sessions where provider in ('claude_code', 'x10_archive') order by id"""):
        msgs = db.execute("""select id, external_id, parent_external_id, seq, role, ts, model, modality, synthetic,
                                    raw_locator, metadata_json
                             from corpus_messages where session_id = ? order by seq""", (s["id"],)).fetchall()
        archive = s["provider"] == "x10_archive"
        writer = wa if archive else w
        product = "savedTranscript" if archive else "gymLedger"
        main_sid = s["external_id"] or s["id"]
        cwd = s["project_dir"] if s["project_dir"] not in (None, "", "/") else None
        seqs, started = {}, set()

        def start(sid, parent, is_sub, source_file):
            if sid in started:
                return
            started.add(sid); seqs[sid] = 0
            writer.add(event_id=eid(product, sid, "meta"), product=product, host="mac", session_id=sid,
                       session_title=s["title"], parent_session_id=parent, is_subagent=is_sub, seq=0,
                       ts_utc=to_ts(s["started_ts"]), role="meta", kind="meta", model=s["model"],
                       content_json=js({"ledgerSessionId": s["id"], "provider": s["provider"],
                                        "startedTs": s["started_ts"], "endedTs": s["ended_ts"],
                                        "duplicateOf": s["duplicate_of"], "sourceFile": source_file,
                                        "sessionMetadata": json.loads(s["metadata_json"] or "{}")}),
                       source_flags=js({"store": "gymLedger", "harness": "savedArchive" if archive else "claudeCode"}),
                       cwd=cwd, lake_path=lake_path, locator=f"corpus_sessions.id={s['id']}")
            if archive:
                a["sessions"] += 1
            elif is_sub:
                c["subagentSessions"] += 1
            else:
                c["sessions"] += 1

        start(main_sid, None, False, json.loads(s["metadata_json"] or "{}").get("source_file"))
        for m in msgs:
            meta = json.loads(m["metadata_json"] or "{}")
            path = source_of.get(m["id"]) or ""
            is_sub = bool(meta.get("sidechain")) or "/subagents/" in path
            if is_sub and not archive:
                agent = os.path.basename(path)[:-len(".jsonl")] if "/subagents/" in path else "sidechain"
                sid = f"{main_sid}:{agent}"
                start(sid, main_sid, True, os.path.basename(path) or None)
            else:
                sid = main_sid
            flags = {"store": "gymLedger", "harness": "savedArchive" if archive else "claudeCode",
                     "synthetic": bool(m["synthetic"]), "harness_injected": bool(meta.get("harness_injected")),
                     "sidechain": bool(meta.get("sidechain")), "sourceFile": os.path.basename(path) or None}
            # Text blocks, tool results, and tool calls of one message, in the order of the raw record.
            parts = [(content_index(b["raw_locator"], b["seq"]), 0, "block", b) for b in blocks.get(m["id"], [])]
            parts += [(content_index(t["raw_locator"], 1000 + t["seq"]), 1, "tool", t) for t in tools.get(m["id"], [])]
            parts.sort(key=lambda p: (p[0], p[1]))
            if not archive:
                c["messages"] += 1
                if not parts:
                    c["messagesWithNoContent"] += 1
            for n, (_, _, what, p) in enumerate(parts):
                seqs[sid] += 1
                row = dict(event_id=eid(product, sid, m["id"], what, p["seq"]), product=product, host="mac",
                           session_id=sid, session_title=s["title"], parent_session_id=main_sid if sid != main_sid else None,
                           is_subagent=sid != main_sid, seq=seqs[sid], native_id=m["external_id"],
                           parent_native_id=m["parent_external_id"], on_main_path=True, ts_utc=to_ts(m["ts"]),
                           model=m["model"], cwd=cwd, lake_path=lake_path,
                           locator=f"corpus_messages.id={m['id']};{p['raw_locator']}")
                if what == "tool":
                    row.update(role="assistant", kind="tool_call", text=p["tool_name"],
                               content_json=js({"toolName": p["tool_name"], **json.loads(p["metadata_json"] or "{}"),
                                                "note": "This database did not keep the tool call's arguments."}),
                               source_flags=js(flags))
                    c["toolCalls"] += 1
                else:
                    f2 = dict(flags, scrubbedCount=p["scrubbed_count"]) if p["scrubbed_count"] else flags
                    kind = "tool_result" if p["kind"] == "tool_result" else "message"
                    row.update(role=m["role"], kind=kind, text=p["text"], source_flags=js(f2))
                    if archive:
                        pass
                    elif kind == "tool_result":
                        c["toolResults"] += 1
                    elif m["role"] == "user":
                        c["userTextBlocks"] += 1; c["userTextChars"] += len(p["text"] or "")
                    else:
                        c["assistantTextBlocks"] += 1
                    if p["scrubbed_count"] and not archive:
                        c["scrubbedBlocks"] += 1
                writer.add(**row)
                if archive:
                    a["events"] += 1
                else:
                    c["events"] += 1
    stats["totalEvents"] = {"gymLedger": w.close(), "savedTranscript": wa.close()}
    return stats


if __name__ == "__main__":
    main()
