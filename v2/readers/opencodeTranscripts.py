"""OpenCode sessions as logged by the oh-my-opencode plugin -> events (product `opencode`).

Raw shape: `archives/agentCleanup20261011SessionHistory/claude-transcripts/ses_<id>.jsonl`, archived
from `~/.claude/transcripts/`. The file names are OpenCode session ids. The lines were written by
the oh-my-opencode plugin, whose Claude Code compatibility hooks append one line per event to
`~/.claude/transcripts/<session id>.jsonl`. Evidence: the `ses_` ids, the tool names (`call_omo_agent`,
`background_output`, `look_at`, `lsp_diagnostics`, `interactive_bash`, `session_search`), and the
three line shapes:
  {"type":"user","timestamp":...,"content":"..."}
  {"type":"tool_use","timestamp":...,"tool_name":...,"tool_input":{...}}
  {"type":"tool_result","timestamp":...,"tool_name":...,"tool_input":{...},"tool_output":{"output":"..."}}
The hook does not log assistant text, so these sessions hold prompts and tool traffic only.
OpenCode's own storage is not in the lake.

Decisions a reader of the table should know
- One file = one session (`session_id` = the `ses_...` id). One line = one event.
- `user` lines -> user/message with `content` as text. The other two shapes carry no role; they
  get assistant/tool_call and tool/tool_result, as the Codex reader does for records without a role.
- Child sessions: a `task` result line carries `tool_output.sessionId`, the session the tool
  started. A session named that way by another file gets `is_subagent=true` and
  `parent_session_id`. A `call_omo_agent` result names the session it started only inside its output
  text ("ses_..."); that link is used too and marked `linkedBy: "outputText"` in the session event.
- The log has no title, model, working folder, or account.
- Copies (rule 9): the same folder was also backed up on 2026-08-19 inside
  `raw/20261110/augustStaging/corpusStaging/x10/AgentOps-2026-08-19/claude-home.tar.zst`
  (`.claude/transcripts/ses_*.jsonl`). Those members are read straight from the archive stream
  (nothing is unpacked into the lake) and merged by session id: the copy with the most lines wins,
  a plain file before an archive member on a tie. The choice list, with how each other copy relates
  to the winner (identical, prefix, notPrefix), is in `warehouse/reports/opencodeTranscriptsCopies.json`.
  For an archive member, `lake_path` is the archive and `locator` is `<member>:line:N`.
"""
import collections, glob, hashlib, json, os, re, sqlite3, tarfile

import zstandard

from common import ROOT, EventWriter, eid, js, lake_rel, latest_snapshot_path, to_ts

PRODUCT = "opencode"
NAME = "opencodeTranscripts"
BASE = os.path.join(ROOT, "lake/raw/20261110c/archives/agentCleanup20261011SessionHistory/claude-transcripts")
TAR = os.path.join(ROOT, "lake/raw/20261110/augustStaging/corpusStaging/x10/AgentOps-2026-08-19/claude-home.tar.zst")
TAR_MEMBER = re.compile(r"(?:^|/)\.claude/transcripts/(ses_[^/]+)\.jsonl$")
REPORTS = os.path.join(ROOT, "warehouse/reports")
SES_RE = re.compile(r"ses_[0-9a-f]{12}[A-Za-z0-9]{14}")


def tar_members(path, pattern):
    """{member name: bytes} of the regular members whose name matches. The archive is streamed, not unpacked."""
    out = {}
    with open(path, "rb") as fh, zstandard.ZstdDecompressor().stream_reader(fh) as stream:
        with tarfile.open(fileobj=stream, mode="r|") as tf:
            for m in tf:
                if m.isfile() and pattern.search(m.name):
                    out[m.name] = tf.extractfile(m).read()
    return out


def parse(data):
    """-> [(line number, raw line, record or None)] for the non-blank lines."""
    out = []
    for n, raw in enumerate(data.split(b"\n"), 1):
        if raw.strip():
            try:
                rec = json.loads(raw)
            except ValueError:
                rec = None
            out.append((n, raw, rec if isinstance(rec, dict) else None))
    return out


def winners():
    """-> ({session id: winning copy}, copies report). A copy: rel, member, rows."""
    cands = collections.defaultdict(list)
    for path in sorted(glob.glob(os.path.join(BASE, "ses_*.jsonl"))):
        with open(path, "rb") as fh:
            cands[os.path.basename(path)[:-6]].append(dict(rel=lake_rel(path), member=None, rows=parse(fh.read())))
    if os.path.exists(TAR):
        for name, data in sorted(tar_members(TAR, TAR_MEMBER).items()):
            cands[TAR_MEMBER.search(name).group(1)].append(dict(rel=lake_rel(TAR), member=name, rows=parse(data)))
    chosen, copies = {}, {}
    for sid, cs in sorted(cands.items()):
        cs.sort(key=lambda c: (-len(c["rows"]), c["member"] is not None, c["rel"]))
        top = [hashlib.md5(raw.rstrip(b"\r")).digest() for _, raw, _ in cs[0]["rows"]]
        listed = []
        for c in cs:
            h = [hashlib.md5(raw.rstrip(b"\r")).digest() for _, raw, _ in c["rows"]]
            listed.append({"path": c["rel"], **({"member": c["member"]} if c["member"] else {}), "records": len(h),
                           "relation": "chosen" if c is cs[0] else "identical" if h == top else
                           "prefix" if top[:len(h)] == h else "notPrefix"})
        chosen[sid], copies[sid] = cs[0], {"chosen": cs[0]["rel"], "candidates": listed}
    return chosen, copies


def output_text(out):
    if isinstance(out, dict) and isinstance(out.get("output"), str):
        return out["output"]
    if isinstance(out, str):
        return out
    return None if out is None else json.dumps(out, ensure_ascii=False)


def main():
    chosen, copies = winners()
    ids = set(chosen)
    # pass 1: which session started which
    parent = {}
    for sid, win in chosen.items():
        for n, _, rec in win["rows"]:
            if not rec or rec.get("type") != "tool_result":
                continue
            out = rec.get("tool_output") if isinstance(rec.get("tool_output"), dict) else {}
            child = out.get("sessionId")
            if rec.get("tool_name") == "task" and child in ids and child != sid:
                parent.setdefault(child, {"session": sid, "tool": "task", "line": n, "agent": out.get("agent"),
                                          "linkedBy": "tool_output.sessionId"})
            elif rec.get("tool_name") == "call_omo_agent":
                for child in SES_RE.findall(output_text(out) or ""):
                    if child in ids and child != sid:
                        parent.setdefault(child, {"session": sid, "tool": "call_omo_agent", "line": n,
                                                  "linkedBy": "outputText"})
    w = EventWriter(PRODUCT, name=NAME)
    stats = collections.Counter()
    unknown, unparsed = collections.Counter(), []
    for sid, win in chosen.items():
        rel, rows = win["rel"], win["rows"]
        where = f"{win['member']}:" if win["member"] else ""      # an archive member is named in the locator
        stamps = [to_ts(r.get("timestamp")) for _, _, r in rows if r]
        stamps = [t for t in stamps if t is not None]
        up = parent.get(sid)
        base = dict(client=None, host="mac", session_id=sid, parent_session_id=up["session"] if up else None,
                    is_subagent=bool(up), lake_path=rel)
        info = {"records": len(rows), "firstTs": min(stamps).isoformat() if stamps else None,
                "lastTs": max(stamps).isoformat() if stamps else None,
                "writer": "oh-my-opencode transcript hook (~/.claude/transcripts)", "startedBy": up,
                "copiesInLake": len(copies[sid]["candidates"]), **({"tarMember": win["member"]} if win["member"] else {})}
        w.add(event_id=eid(PRODUCT, sid, "session"), seq=0, role="meta", kind="meta",
              ts_utc=min(stamps) if stamps else None, content_json=js(info), locator="session", **base)
        stats["sessions"] += 1
        for seq, (n, raw, rec) in enumerate(rows, 1):
            loc = f"line:{n}"
            common = dict(event_id=eid(PRODUCT, sid, loc), seq=seq, locator=where + loc, **base)
            if rec is None:
                unparsed.append(f"{rel}:{n}")
                w.add(role="meta", kind="meta", text=raw.decode("utf-8", "replace").rstrip("\r\n"),
                      source_flags=js({"parseError": True}), **common)
                continue
            t, ts = rec.get("type"), to_ts(rec.get("timestamp"))
            extra = {k: v for k, v in rec.items() if k not in ("type", "timestamp", "content")}
            if t in ("user", "assistant") and isinstance(rec.get("content"), str):
                text = rec["content"]
                w.add(role=t, kind="message", ts_utc=ts, text=text if text != "" else None, content_json=js(extra),
                      source_flags=js({"type": t}), **common)
                stats[f"{t}/message"] += 1
            elif t == "tool_use":
                w.add(role="assistant", kind="tool_call", ts_utc=ts,
                      text=f"{rec.get('tool_name')}\n{json.dumps(rec.get('tool_input'), ensure_ascii=False)}",
                      content_json=js({k: v for k, v in rec.items() if k not in ("type", "timestamp")}),
                      source_flags=js({"type": t, "tool": rec.get("tool_name")}), **common)
                stats["assistant/tool_call"] += 1
            elif t == "tool_result":
                out = rec.get("tool_output")
                plain = isinstance(out, dict) and set(out) == {"output"} and isinstance(out["output"], str)
                cj = {"tool_input": rec.get("tool_input")}
                if not plain:                          # keep the fields that are not the output text
                    cj["tool_output"] = ({k: v for k, v in out.items() if k != "output"}
                                         if isinstance(out, dict) and isinstance(out.get("output"), str) else out)
                flags = {"type": t, "tool": rec.get("tool_name")}
                if isinstance(out, dict) and out.get("sessionId"):
                    flags["startedSession"] = out["sessionId"]
                text = output_text(out)
                w.add(role="tool", kind="tool_result", ts_utc=ts, text=text if text != "" else None,
                      content_json=js(cj), source_flags=js(flags), **common)
                stats["tool/tool_result"] += 1
            else:
                unknown[str(t)] += 1
                w.add(role="meta", kind="meta", ts_utc=ts, content_json=js(rec), source_flags=js({"type": t}), **common)
                stats["meta/meta"] += 1

    # Also ingest OpenCode v2 SQLite sessions (`macLive/opencodeDb.sqlite` or live ~/.local/share/opencode/opencode.db)
    db_path = latest_snapshot_path("macLive/opencodeDb.sqlite")
    if not db_path:
        live_oc = os.path.expanduser("~/.local/share/opencode/opencode.db")
        if os.path.isfile(live_oc):
            db_path = live_oc
    if db_path and os.path.isfile(db_path):
        rel_db = lake_rel(db_path)
        try:
            con = sqlite3.connect(f"file:{db_path}?mode=ro&immutable=1", uri=True)
            con.row_factory = sqlite3.Row
            tbls = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            if {"session_v2", "session_message"}.issubset(tbls):
                parts_by_msg = collections.defaultdict(list)
                if "session_part" in tbls:
                    for pr in con.execute("SELECT message_id, ordinal, type, data FROM session_part ORDER BY ordinal ASC"):
                        parts_by_msg[pr["message_id"]].append((pr["ordinal"], pr["type"], pr["data"]))
                for srow in con.execute("SELECT * FROM session_v2 ORDER BY time_created ASC"):
                    sid = str(srow["id"])
                    if sid in chosen:
                        continue
                    stats["sessions"] += 1
                    base = dict(
                        client="cli",
                        host="mac",
                        session_id=sid,
                        session_title=srow["title"] or srow["slug"] or None,
                        parent_session_id=srow["parent_id"] or None,
                        is_subagent=bool(srow["parent_id"]),
                        cwd=srow["directory"] or None,
                        lake_path=rel_db,
                    )
                    w.add(
                        event_id=eid(PRODUCT, sid, "meta"),
                        seq=0,
                        role="meta",
                        kind="meta",
                        ts_utc=to_ts(srow["time_created"]),
                        model=srow["model"] or None,
                        content_json=js({k: srow[k] for k in srow.keys()}),
                        source_flags=js({"source": "opencodeDb.sqlite", "agent": srow["agent"]}),
                        locator=f"session_v2:{sid}",
                        **base,
                    )
                    seq = 0
                    mrows = con.execute(
                        "SELECT id, type, seq, time_created, data FROM session_message WHERE session_id = ? ORDER BY seq ASC, time_created ASC",
                        (sid,),
                    ).fetchall()
                    for mr in mrows:
                        mid = str(mr["id"])
                        mtype = str(mr["type"] or "meta")
                        ts = to_ts(mr["time_created"])
                        try:
                            d = json.loads(mr["data"]) if mr["data"] else {}
                        except ValueError:
                            d = {"_raw": mr["data"]}
                        model_val = None
                        if isinstance(d.get("model"), dict):
                            model_val = d["model"].get("id")
                        elif isinstance(d.get("model"), str):
                            model_val = d["model"]

                        evs = []
                        if mtype == "user":
                            txt = d.get("text") or ((d.get("metadata") or {}).get("displayText") if isinstance(d.get("metadata"), dict) else None)
                            evs.append(("user", "message", txt, js(d)))
                        elif mtype == "assistant":
                            # Emit reasoning / text parts if recorded in session_part or content blocks
                            mparts = parts_by_msg.get(mid) or []
                            if mparts:
                                for _, ptype, pdata in mparts:
                                    try:
                                        pd = json.loads(pdata) if pdata else {}
                                    except ValueError:
                                        pd = {"text": pdata}
                                    if ptype == "reasoning":
                                        evs.append(("assistant", "thinking", pd.get("text"), js(pd)))
                                    elif ptype == "text":
                                        evs.append(("assistant", "message", pd.get("text"), js(pd)))
                                    else:
                                        evs.append(("assistant", "meta", pd.get("text"), js(pd)))
                            else:
                                content = d.get("content")
                                if isinstance(content, list):
                                    for blk in content:
                                        if not isinstance(blk, dict):
                                            continue
                                        bt = blk.get("type")
                                        if bt in ("reasoning", "thinking"):
                                            evs.append(("assistant", "thinking", blk.get("text") or blk.get("thinking"), js(blk)))
                                        elif bt == "text":
                                            evs.append(("assistant", "message", blk.get("text"), js(blk)))
                                        elif bt in ("tool-call", "tool_use"):
                                            evs.append(("assistant", "tool_call", f"{blk.get('toolName') or blk.get('name')}\n{js(blk.get('args') or blk.get('input')) or ''}", js(blk)))
                                        elif bt in ("tool-result", "tool_result"):
                                            evs.append(("tool", "tool_result", str(blk.get("result") or blk.get("output") or ""), js(blk)))
                                        else:
                                            evs.append(("assistant", "meta", None, js(blk)))
                                elif isinstance(content, str):
                                    evs.append(("assistant", "message", content, js(d)))
                                else:
                                    evs.append(("assistant", "meta", None, js(d)))
                        else:
                            evs.append(("meta", "meta", None, js(d)))

                        for bi, (role, kind, txt, cj) in enumerate(evs):
                            seq += 1
                            stats[f"{role}/{kind}"] += 1
                            w.add(
                                event_id=eid(PRODUCT, sid, mid, bi),
                                seq=seq,
                                native_id=mid,
                                ts_utc=ts,
                                role=role,
                                kind=kind,
                                model=model_val if role == "assistant" else None,
                                text=txt if isinstance(txt, str) and txt != "" else None,
                                content_json=cj,
                                source_flags=js({"source": "opencodeDb.sqlite", "type": mtype}),
                                locator=f"session_message:{mid}#{bi}",
                                **base,
                            )
                    copies[sid] = {"chosen": rel_db, "candidates": [{"path": rel_db, "records": len(mrows), "relation": "chosen"}]}
            con.close()
        except sqlite3.Error:
            pass

    total = w.close()
    os.makedirs(REPORTS, exist_ok=True)
    with open(os.path.join(REPORTS, f"{NAME}Copies.json"), "w", encoding="utf-8") as fh:
        json.dump(copies, fh, indent=1)
    summary = {"sessions": stats.pop("sessions"), "events": total, "eventsByRoleKind": dict(stats),
               "unknownRecordTypes": dict(unknown), "unparsedLines": unparsed,
               "childSessions": len(parent), "childLinks": dict(collections.Counter(v["linkedBy"] for v in parent.values())),
               "copyRelations": dict(collections.Counter(c["relation"] for v in copies.values() for c in v["candidates"])),
               "sessionsWithSeveralCopies": sum(1 for v in copies.values() if len(v["candidates"]) > 1),
               "shorterCopiesNotPrefix": sum(1 for v in copies.values() for c in v["candidates"] if c["relation"] == "notPrefix")}
    with open(os.path.join(REPORTS, f"{NAME}ReaderStats.json"), "w", encoding="utf-8") as fh:
        json.dump(summary, fh, indent=1)
    print(json.dumps(summary, indent=1))
    return total


if __name__ == "__main__":
    main()
