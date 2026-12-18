"""Gemini CLI (live Mac copies of ~/.gemini/tmp and ~/.gemini/history) -> events.

Raw shape: `geminiTmp/<project>/chats/session-<time>-<id>.jsonl`. Line 1 is the session
header (`sessionId`, `projectHash`, `startTime`, `kind`). Other lines are either a
message (`id`, `timestamp`, `type` user|gemini, `content`, gemini also `thoughts`,
`tokens`, `model`, `toolCalls` with args and result) or `{"$set": {...}}` updates to
the header. The CLI rewrites a message by appending a new line with the same `id`
(for example to add `toolCalls`); the last line for an id is its final form and
keeps the position of the first. `geminiTmp/<project>/logs.json` is the prompt log
(`sessionId`, `type`, `message`, `timestamp`); a log session with no chat file is
emitted from the log alone. `.project_root` (in geminiTmp and geminiHistory) names
the working folder.

Roles: `gemini` records -> `assistant`; a user record holding only
`functionResponse` blocks -> `role="user", kind="tool_result"`.
"""
import glob, json, os
from collections import Counter, defaultdict

from common import RAW, EventWriter, eid, js, lake_rel, snapshot_paths, to_ts

PRODUCT = "geminiCli"
TMP_ROOTS = list(reversed(snapshot_paths("macLive/geminiTmp"))) + (
    [os.path.expanduser("~/.gemini/tmp")] if os.path.isdir(os.path.expanduser("~/.gemini/tmp")) else []
)
HIST_ROOTS = list(reversed(snapshot_paths("macLive/geminiHistory"))) + (
    [os.path.expanduser("~/.gemini/history")] if os.path.isdir(os.path.expanduser("~/.gemini/history")) else []
)
REPORTS = os.path.join(os.path.expanduser("~"), "data/aiCorpus/warehouse/reports")


def project_root(project):
    for d in TMP_ROOTS + HIST_ROOTS:
        p = os.path.join(d, project, ".project_root")
        if os.path.exists(p):
            return open(p, encoding="utf-8").read().strip()
    return None


def fr_text(fr):
    resp = (fr or {}).get("response")
    if isinstance(resp, dict) and isinstance(resp.get("output"), str):
        return resp["output"]
    return json.dumps(resp, ensure_ascii=False) if resp is not None else None


def select_winning_copy(cands):
    """Pick the candidate with the most records; on ties prefer earlier root_idx (sealed lake snapshot over live)."""
    return sorted(cands, key=lambda c: (-c[0], c[1], c[2]))[0]


def main():
    w = EventWriter(PRODUCT)
    stats, unknown, copies = Counter(), Counter(), {}
    chat_sids = set()
    # Discover chat files across all snapshots + live ~/.gemini/tmp; keep winning (longest) copy per sessionId
    cand_by_sid = defaultdict(list)
    all_files = []
    for root_idx, troot in enumerate(TMP_ROOTS):
        for path in sorted(glob.glob(os.path.join(troot, "*/chats/*.jsonl"))):
            all_files.append((root_idx, path))
    for root_idx, path in all_files:
        header, order, final, sets, n_lines, rewrites = None, [], {}, [], 0, 0
        for n, line in enumerate(open(path, encoding="utf-8", errors="replace"), 1):
            if not line.strip():
                continue
            n_lines += 1
            d = json.loads(line)
            if n == 1 and "sessionId" in d and "type" not in d:
                header = d
            elif "$set" in d:
                sets.append(d["$set"])
            elif d.get("id") is not None:
                if d["id"] in final:
                    rewrites += 1
                else:
                    order.append(d["id"])
                final[d["id"]] = (n, d)
            else:
                unknown["lineWithoutId"] += 1
                order.append(f"line{n}")
                final[f"line{n}"] = (n, d)
        sid = (header or {}).get("sessionId") or os.path.basename(path)[:-6]
        cand_by_sid[sid].append((n_lines, root_idx, path, header, order, final, sets, rewrites))

    for sid, cands in sorted(cand_by_sid.items()):
        n_lines, _, path, header, order, final, sets, rewrites = select_winning_copy(cands)
        rel = lake_rel(path)
        project = path.split(os.sep)[-3]
        chat_sids.add(sid)
        stats["rewrittenLines"] += rewrites
        cwd = project_root(project)
        base = dict(client="cli", host="mac", session_id=sid, session_title=None, is_subagent=False, cwd=cwd,
                    lake_path=rel)
        meta = dict(header or {}, project=project, setUpdates=len(sets))
        if sets:
            meta["lastSet"] = sets[-1]
        w.add(event_id=eid(PRODUCT, sid, "meta"), seq=0, role="meta", kind="meta",
              ts_utc=to_ts((header or {}).get("startTime")), content_json=js(meta), on_main_path=True,
              source_flags=js({"kind": (header or {}).get("kind")}), locator="line:1", **base)
        seq = 0
        for mid in order:
            n, d = final[mid]
            t = d.get("type")
            ts = d.get("timestamp")
            evs = []
            if t == "user":
                c = d.get("content")
                blocks = c if isinstance(c, list) else [{"text": c}]
                texts = [b["text"] for b in blocks if isinstance(b, dict) and "text" in b]
                frs = [b for b in blocks if isinstance(b, dict) and "functionResponse" in b]
                other = [b for b in blocks if not (isinstance(b, dict) and ("text" in b or "functionResponse" in b))]
                if other:
                    unknown["userBlock:other"] += 1
                if texts or not frs:
                    evs.append(("user", "message", "\n".join(texts) if texts else None,
                                js(c) if isinstance(c, list) and (len(c) > 1 or other) else None, js(other), {}, ts))
                for b in frs:
                    fr = b["functionResponse"]
                    evs.append(("user", "tool_result", fr_text(fr), js(b), None, {"tool": fr.get("name")}, ts))
            elif t == "gemini":
                th = d.get("thoughts") or []
                if th:
                    text = "\n\n".join(f"{x.get('subject') or ''}\n{x.get('description') or ''}" for x in th)
                    evs.append(("assistant", "thinking", text, js(th), None, {}, th[0].get("timestamp") or ts))
                content = d.get("content")
                tcs = d.get("toolCalls") or []
                if content or not (th or tcs):
                    evs.append(("assistant", "message", content if isinstance(content, str) else None,
                                None if isinstance(content, str) else js(content), None, {}, ts))
                for tc in tcs:
                    fl = {"tool": tc.get("name"), "status": tc.get("status")}
                    call = {k: v for k, v in tc.items() if k not in ("result", "resultDisplay")}
                    evs.append(("assistant", "tool_call", f"{tc.get('name')}\n{json.dumps(tc.get('args'), ensure_ascii=False)}",
                                js(call), None, fl, tc.get("timestamp") or ts))
                    if tc.get("result") is not None or tc.get("resultDisplay") is not None:
                        res = tc.get("result")
                        parts = [fr_text(r.get("functionResponse")) for r in res or [] if isinstance(r, dict)
                                 and "functionResponse" in r]
                        text = "\n".join(p for p in parts if p is not None) if parts else tc.get("resultDisplay")
                        evs.append(("tool", "tool_result", text,
                                    js({"result": res, "resultDisplay": tc.get("resultDisplay")}), None, fl,
                                    tc.get("timestamp") or ts))
            else:
                unknown[f"type:{t}"] += 1
                evs.append(("meta", "meta", None, js(d), None, {"type": t}, ts))
            for bi, (role, kind, text, cj, att, fl, ets) in enumerate(evs):
                seq += 1
                stats[f"{role}:{kind}"] += 1
                w.add(event_id=eid(PRODUCT, sid, mid, bi), seq=seq, native_id=d.get("id"), ts_utc=to_ts(ets),
                      role=role, kind=kind, model=d.get("model") if role == "assistant" else None, text=text,
                      content_json=cj, attachments=att, source_flags=js(dict(fl, type=t, tokens=d.get("tokens"))),
                      on_main_path=True, locator=f"line:{n}" + (f"#{bi}" if bi else ""), **base)
        copies[sid] = {"candidates": [{"path": lake_rel(c[2]), "records": c[0]} for c in cands], "chosen": rel}

    # prompt logs: sessions that have no chat file are emitted from the longest log copy across snapshots
    log_cands = defaultdict(list)
    for root_idx, troot in enumerate(TMP_ROOTS):
        for lp in sorted(glob.glob(os.path.join(troot, "*/logs.json"))):
            project = lp.split(os.sep)[-2]
            by_sid = defaultdict(list)
            try:
                rows = json.load(open(lp, encoding="utf-8"))
            except Exception:
                continue
            for i, d in enumerate(rows):
                if isinstance(d, dict) and d.get("sessionId"):
                    by_sid[d["sessionId"]].append((i, d))
            for sid, items in by_sid.items():
                log_cands[sid].append((len(items), root_idx, lp, project, items))

    for sid, lcands in sorted(log_cands.items()):
        if sid in chat_sids:
            stats["logEntriesWithChat(notEmitted)"] += lcands[0][0]
            continue
        _, _, lp, project, items = select_winning_copy(lcands)
        rel = lake_rel(lp)
        base = dict(client="cli", host="mac", session_id=sid, session_title=None, is_subagent=False,
                    cwd=project_root(project), lake_path=rel)
        w.add(event_id=eid(PRODUCT, sid, "meta"), seq=0, role="meta", kind="meta", ts_utc=to_ts(items[0][1].get("timestamp")),
              content_json=js({"project": project, "source": "logs.json only; no chat file"}), on_main_path=True,
              source_flags=js({"logOnly": True}), locator="logs.json", **base)
        for seq, (i, d) in enumerate(items, 1):
            role = d.get("type")
            stats[f"log:{role}"] += 1
            w.add(event_id=eid(PRODUCT, sid, "log", d.get("messageId", i)), seq=seq, native_id=str(d.get("messageId")),
                  ts_utc=to_ts(d.get("timestamp")), role=role, kind="message" if role in ("user", "gemini") else "meta",
                  text=d.get("message"), source_flags=js({"file": "logs.json", "logOnly": True}), on_main_path=True,
                  locator=f"logs.json[{i}]", **base)
        copies[sid] = {"candidates": [{"path": lake_rel(c[2]), "records": c[0]} for c in lcands], "chosen": rel}
    other = sorted({lake_rel(p) for troot in TMP_ROOTS for p in glob.glob(os.path.join(troot, "*", "*"))
                    if os.path.isfile(p) and not p.endswith((".project_root", "logs.json"))})
    total = w.close()
    os.makedirs(REPORTS, exist_ok=True)
    json.dump(copies, open(os.path.join(REPORTS, "geminiCliCopies.json"), "w"), indent=1)
    summary = {"chatFiles": len(all_files), "sessions": len(copies), "events": total, "stats": dict(stats),
               "unknownTypes": dict(unknown), "otherFilesNotEmitted": other}
    json.dump(summary, open(os.path.join(REPORTS, "geminiCliReaderStats.json"), "w"), indent=1)
    print(json.dumps(summary, indent=1))
    return total


if __name__ == "__main__":
    main()
