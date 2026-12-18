"""Claude Code typed-prompt history (`~/.claude/history.jsonl`) -> events (product `claudeCodeHistory`).

Raw shape: one line per prompt as typed at the terminal:
`{display, pastedContents, timestamp (ms), project, sessionId}`. `display` is the prompt text with
pasted blocks shown as placeholders such as "[Pasted text #1 +40 lines]"; the pasted text itself,
or only its hash, is in `pastedContents`.

- Session = the line's `sessionId`, so rows join to the `claudeCode` product. These prompts also
  appear in the session logs; this product is the record the terminal keeps of what was typed.
- The file has no role field. Every line is a prompt entered by the person at the terminal, so
  rows get `role="user", kind="message"`. `text` is `display`, unmodified.
- Copies: history files are grouped by host. The file with the most lines wins; the choice goes to
  `warehouse/reports/claudeCodeHistoryCopies.json`.
"""
import collections, hashlib, json, os

from common import RAW, ROOT, EventWriter, eid, js, lake_rel, rel_in_snapshot, snapshot_roots, to_ts

REPORTS = os.path.join(ROOT, "warehouse/reports")
PRODUCT = "claudeCodeHistory"
NAMES = {"history.jsonl", "claudeHistory.jsonl"}
HOSTS = [("macLive/", "mac"), ("fgBackstage/", "fgBackstage"),
         ("gathered/claudeHistoryReview/macPreReset20260819/", "mac"),
         ("gathered/claudeHistoryReview/hermesStagingMac20260812Only/", "mac"),
         ("gathered/claudeHistoryReview/fgBackstage/", "fgBackstage"),
         ("gathered/claudeHistoryReview/windowsDrive/", "windows"),
         ("augustStaging/corpusStaging/3080/", "fgBackstage"), ("augustStaging/corpusStaging/x10/", "wsl")]


def is_history(path):
    with open(path, "rb") as fh:
        for raw in fh:
            if raw.strip():
                try:
                    r = json.loads(raw)
                except ValueError:
                    return False
                return isinstance(r, dict) and "display" in r and "pastedContents" in r
    return False


def lines(path):
    with open(path, "rb") as fh:
        return [(n, raw) for n, raw in enumerate(fh, 1) if raw.strip()]


def main():
    found = collections.defaultdict(list)                 # host -> history files across all snapshots + live Mac
    for _, snap_root in snapshot_roots():
        for root, _, files in os.walk(snap_root):
            for name in files:
                if name in NAMES:
                    path = os.path.join(root, name)
                    rel = rel_in_snapshot(path)
                    if is_history(path):
                        host = next((h for p, h in HOSTS if rel.startswith(p)), None)
                        found[host].append(path)
    live_hist = os.path.expanduser("~/.claude/history.jsonl")
    if os.path.isfile(live_hist) and is_history(live_hist):
        found["mac"].append(live_hist)
    w = EventWriter(PRODUCT)
    copies, n_sessions, bad = {}, 0, []
    for host, paths in sorted(found.items(), key=lambda kv: str(kv[0])):
        read = {p: lines(p) for p in paths}
        paths.sort(key=lambda p: (-len(read[p]), not rel_in_snapshot(p).startswith("macLive/"), p))
        win = paths[0]
        top = [hashlib.md5(raw.rstrip(b"\r\n")).digest() for _, raw in read[win]]
        cands = []
        for p in paths:
            h = [hashlib.md5(raw.rstrip(b"\r\n")).digest() for _, raw in read[p]]
            cands.append({"path": lake_rel(p), "records": len(h), "relation": "chosen" if p == win else
                          "identical" if h == top else "prefix" if top[:len(h)] == h else "notPrefix"})
        copies[f"history:{host}"] = {"chosen": lake_rel(win), "candidates": cands}
        rel = lake_rel(win)
        sessions = collections.OrderedDict()               # session id -> its lines, in file order
        for n, raw in read[win]:
            try:
                r = json.loads(raw)
            except ValueError:
                r = None
            if not isinstance(r, dict):
                bad.append(f"{rel}:{n}")
                r = {"_raw": raw.decode("utf-8", "replace").rstrip("\r\n")}
            sessions.setdefault(r.get("sessionId") or f"noSession:{host}", []).append((n, r))
        for sid, recs in sessions.items():
            n_sessions += 1
            base = dict(client="cli", host=host, session_id=sid, is_subagent=False, lake_path=rel)
            stamps = [r.get("timestamp") for _, r in recs if r.get("timestamp")]
            w.add(event_id=eid(PRODUCT, host, sid, "session"), seq=0, role="meta", kind="meta",
                  ts_utc=to_ts(min(stamps)) if stamps else None, cwd=recs[0][1].get("project"),
                  content_json=js({"sessionId": sid, "prompts": len(recs), "project": recs[0][1].get("project"),
                                   "firstLine": recs[0][0], "lastLine": recs[-1][0],
                                   "copiesInLake": len(cands)}), locator="session", **base)
            for seq, (n, r) in enumerate(recs, 1):
                if "_raw" in r:
                    w.add(event_id=eid(PRODUCT, host, sid, n), seq=seq, role="meta", kind="meta", text=r["_raw"],
                          source_flags=js({"parseError": True}), locator=f"line:{n}", **base)
                    continue
                pasted = r.get("pastedContents") or {}
                att = [{"type": "pasted" + str(v.get("type", "")).capitalize(), "id": v.get("id"),
                        **({"chars": len(v["content"])} if isinstance(v.get("content"), str) else {}),
                        **({"contentHash": v["contentHash"]} if v.get("contentHash") else {})}
                       for v in pasted.values() if isinstance(v, dict)]
                extra = {k: v for k, v in r.items() if k not in ("display", "pastedContents", "timestamp", "project",
                                                                  "sessionId")}
                w.add(event_id=eid(PRODUCT, host, sid, n), seq=seq, role="user", kind="message",
                      ts_utc=to_ts(r.get("timestamp")), text=r.get("display"),
                      content_json=js({"pastedContents": pasted, **extra}) if pasted or extra else None,
                      attachments=js(att), cwd=r.get("project"), locator=f"line:{n}", **base)
    total = w.close()
    os.makedirs(REPORTS, exist_ok=True)
    with open(os.path.join(REPORTS, "claudeCodeHistoryCopies.json"), "w", encoding="utf-8") as fh:
        json.dump(copies, fh, indent=1)
    print(f"[{PRODUCT}] {n_sessions} sessions, {total} events from {len(copies)} hosts; unparsed lines: {len(bad)}")
    return total


if __name__ == "__main__":
    main()
