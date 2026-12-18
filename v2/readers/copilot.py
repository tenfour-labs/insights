"""VS Code Copilot Chat (Mac workspaceStorage copies) -> events.

Raw shape: `<workspaceHash>/workspace.json` names the folder; `chatSessions/<sessionId>.jsonl`
is an edit log of one chat. Line kind 0 holds the starting state, kind 1 sets the
value at path `k`, kind 2 appends `v` to the list at `k` (after cutting it to index
`i` when given), kind 3 deletes `k`. Replaying the log gives the final session:
`requests[]`, each with the user's `message`, the `response` parts (markdown text,
thinking, tool invocations, edits, progress notes), and `result` (model metadata,
the rendered prompt, `toolCallRounds` with arguments, `toolCallResults` with outputs).

Events per request: the user message; each response part in order (markdown parts
-> assistant `message`, `thinking` -> `thinking`, `toolInvocationSerialized` ->
`tool_call` followed by its `tool_result` when the result holds output, anything
else -> assistant `meta` with the raw part); one `meta` event with `result`.
"""
import glob, json, os
from collections import Counter

from common import RAW, EventWriter, eid, js, lake_rel, to_ts

PRODUCT = "copilot"
BASE = os.path.join(RAW, "gathered/claudeHistoryReview/macOtherTools/vscodeCopilot")
REPORTS = os.path.join(os.path.expanduser("~"), "data/aiCorpus/warehouse/reports")
KNOWN_PARTS = {None, "markdownContent", "thinking", "toolInvocationSerialized", "mcpServersStarting",
               "progressTaskSerialized", "undoStop", "codeblockUri", "textEditGroup", "inlineReference"}


def replay(path):
    state, n = None, 0
    for line in open(path, encoding="utf-8"):
        if not line.strip():
            continue
        n += 1
        e = json.loads(line)
        k = e.get("kind")
        if k == 0:
            state = e["v"]
            continue
        *head, last = e["k"]
        o = state
        for x in head:
            o = o[x]
        if k == 1:
            o[last] = e["v"]
        elif k == 2:
            arr = o.setdefault(last, []) if isinstance(o, dict) else o[last]
            if e.get("i") is not None:
                del arr[e["i"]:]
            arr.extend(e["v"])
        elif k == 3:
            del o[last]
        else:
            raise ValueError(f"{path}: unknown log kind {k}")
    return state, n


def leaf_text(node, out):
    """toolCallResults hold prompt-tsx trees; collect the text leaves in order."""
    if isinstance(node, dict):
        if isinstance(node.get("text"), str):
            out.append(node["text"])
        if isinstance(node.get("value"), str) and node.get("$mid") is not None and "node" not in node:
            out.append(node["value"])
        for v in node.values():
            if isinstance(v, (dict, list)):
                leaf_text(v, out)
    elif isinstance(node, list):
        for v in node:
            leaf_text(v, out)
    return out


def main():
    files = sorted(glob.glob(os.path.join(BASE, "*/chatSessions/*.jsonl")))
    by_sid = {}
    for p in files:
        state, n = replay(p)
        by_sid.setdefault(state["sessionId"], []).append((p, n, state))
    w = EventWriter(PRODUCT)
    copies, unknown, stats = {}, Counter(), Counter()
    for sid, cands in sorted(by_sid.items()):
        cands.sort(key=lambda c: (-c[1], c[0]))
        path, n, st = cands[0]
        rel = lake_rel(path)
        lines = open(path, encoding="utf-8").read().splitlines()
        copies[sid] = {"candidates": [{"path": lake_rel(p), "records": m} for p, m, _ in cands], "chosen": rel,
                       "shorterCopiesNotPrefix": sum(1 for p, m, _ in cands[1:]
                                                     if open(p, encoding="utf-8").read().splitlines() != lines[:m])}
        wsj = os.path.join(os.path.dirname(os.path.dirname(path)), "workspace.json")
        ws = json.load(open(wsj)) if os.path.exists(wsj) else {}
        folder = ws.get("folder") or ws.get("workspace")
        cwd = folder[7:] if folder and folder.startswith("file://") else folder
        sel = ((st.get("inputState") or {}).get("selectedModel") or {})
        base = dict(client="ide", host="mac", session_id=sid, session_title=st.get("customTitle"),
                    is_subagent=False, cwd=cwd, lake_path=rel)
        meta = {k: v for k, v in st.items() if k not in ("requests",)}
        meta["workspace"] = ws
        w.add(event_id=eid(PRODUCT, sid, "meta"), seq=0, role="meta", kind="meta", ts_utc=to_ts(st.get("creationDate")),
              model=sel.get("identifier"), content_json=js(meta), on_main_path=True, locator="replayed state", **base)
        seq = 0
        for ri, r in enumerate(st.get("requests") or []):
            rid = r.get("requestId")
            ts = to_ts(r.get("timestamp"))
            res = r.get("result") or {}
            md = res.get("metadata") or {}
            resolved = md.get("resolvedModel") or r.get("modelId")
            msg = r.get("message") or {}
            vars_ = (r.get("variableData") or {}).get("variables") or []
            rflags = {"mode": (r.get("modeInfo") or {}).get("kind") or (r.get("modeInfo") or {}).get("modeId"),
                      "agent": (r.get("agent") or {}).get("id")}
            seq += 1
            stats["user:message"] += 1
            other = {k: v for k, v in r.items() if k not in ("message", "response", "result", "variableData")}
            w.add(event_id=eid(PRODUCT, sid, rid or ri), seq=seq, native_id=rid, ts_utc=ts, role="user", kind="message",
                  model=r.get("modelId"), text=msg.get("text"), content_json=js({"message": msg, "request": other}),
                  attachments=js(vars_), source_flags=js({k: v for k, v in rflags.items() if v}), on_main_path=True,
                  locator=f"requests[{ri}].message", **base)
            # round ids carry a "__vscode-<n>" suffix that the response part's toolCallId lacks
            rounds = {(tc.get("id") or "").split("__vscode-")[0]: tc
                      for rd in md.get("toolCallRounds") or [] for tc in rd.get("toolCalls") or []}
            results = {k.split("__vscode-")[0]: v for k, v in (md.get("toolCallResults") or {}).items()}
            for pi, part in enumerate(r.get("response") or []):
                pk = part.get("kind")
                if pk not in KNOWN_PARTS:
                    unknown[pk] += 1
                loc = f"requests[{ri}].response[{pi}]"
                ev = []
                if pk in (None, "markdownContent"):
                    val = part.get("value")
                    text = val.get("value") if isinstance(val, dict) else val
                    ev.append(("assistant", "message", text, js(part) if set(part) - {"value"} else None, {}))
                elif pk == "thinking":
                    val = part.get("value")
                    text = "".join(val) if isinstance(val, list) else val
                    ev.append(("assistant", "thinking", text, js(part), {}))
                elif pk == "toolInvocationSerialized":
                    tcid = part.get("toolCallId")
                    call = rounds.get(tcid) or {}
                    name = call.get("name") or part.get("toolId")
                    args = call.get("arguments")
                    ev.append(("assistant", "tool_call", f"{name}\n{args if args is not None else ''}",
                               js({"part": part, "call": call or None}), {"tool": name, "toolId": part.get("toolId")}))
                    if tcid in results:
                        ev.append(("tool", "tool_result", "".join(leaf_text(results[tcid], [])) or None,
                                   js(results[tcid]), {"tool": name}))
                else:
                    ev.append(("assistant", "meta", None, js(part), {"part": pk}))
                for bi, (role, kind, text, cj, fl) in enumerate(ev):
                    seq += 1
                    stats[f"{role}:{kind}"] += 1
                    w.add(event_id=eid(PRODUCT, sid, rid or ri, pi, bi), seq=seq, native_id=r.get("responseId"),
                          parent_native_id=rid, ts_utc=ts, role=role, kind=kind,
                          model=resolved if role == "assistant" else None, text=text, content_json=cj,
                          source_flags=js(dict(fl, responsePartKind=pk)), on_main_path=True,
                          locator=loc + (f"#{bi}" if bi else ""), **base)
            seq += 1
            stats["meta:result"] += 1
            w.add(event_id=eid(PRODUCT, sid, rid or ri, "result"), seq=seq, native_id=rid, ts_utc=ts, role="meta",
                  kind="meta", model=resolved, content_json=js(res), on_main_path=True,
                  locator=f"requests[{ri}].result", **base)
    total = w.close()
    os.makedirs(REPORTS, exist_ok=True)
    json.dump(copies, open(os.path.join(REPORTS, "copilotCopies.json"), "w"), indent=1)
    summary = {"files": len(files), "sessions": len(by_sid), "events": total, "stats": dict(stats),
               "unknownResponsePartKinds": dict(unknown)}
    json.dump(summary, open(os.path.join(REPORTS, "copilotReaderStats.json"), "w"), indent=1)
    print(json.dumps(summary, indent=1))
    return total


if __name__ == "__main__":
    main()
