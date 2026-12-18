"""Prompts that survive only in the August 2026 warehouse database -> events.

The August build stored the text of each prompt it judged human, plus pointers
to raw files. Some of those raw files were deleted later (a pre-reinstall backup
folder, opencode and pi data), so for those sessions the August database is the
only copy of Darrell's words. This reader emits every prompt row the August
database holds. buildWarehouse.py then keeps only the ones whose session has no
raw log in the lake, and marks the rest as copies.

Two limits, both recorded in source_flags:
  - The text was already cleaned by the August rules (inserted blocks removed).
  - No model text exists for these rows. Only the prompt survived.
"""
import os, sqlite3

from common import ROOT, EventWriter, eid, js, lake_rel, to_ts

DB = os.path.join(ROOT, "lake/raw/20261110b/augustStaging/augustWarehouse.sqlite")
HOSTS = {"mac-live": "mac", "preos-20260811": "mac", "agentops-20260819": "mac", "3080-staged": "fgBackstage",
         "x10-wsl": "wsl", "x10-prewipe-linux": "fgBackstage", "x10-prewipe-windows": "windows", "g5-exports": "export"}


def main():
    con = sqlite3.connect(f"file:{DB}?mode=ro&immutable=1", uri=True)
    rows = con.execute("""
        select s.id, s.harness, s.host, s.native_session_id, s.cwd, s.git_branch, s.started_at_utc, s.is_sidechain,
               t.id, t.seq, t.native_uuid, t.author_class, t.ts_utc, p.text, p.stripped_spans_json, p.has_image,
               f.batch, f.path
        from user_prompts p join turns t on t.id = p.turn_id join sessions s on s.id = t.session_id
        join source_files f on f.id = s.source_file_id
        order by s.id, t.seq""").fetchall()
    w = EventWriter("augustDb")
    rel = lake_rel(DB)
    seen_sessions = set()
    for (sid, harness, host, native, cwd, branch, started, side, tid, seq, uuid, cls, ts, text, spans, has_image,
         batch, path) in rows:
        session_id = f"{harness}:{native or 'august-' + str(sid)}"
        base = dict(client=harness, host=HOSTS.get(host, host), session_id=session_id, is_subagent=bool(side),
                    cwd=cwd, git_branch=branch, on_main_path=True, lake_path=rel)
        key = (session_id, sid)
        if key not in seen_sessions:
            seen_sessions.add(key)
            w.add(event_id=eid("augustDb", sid, "meta"), seq=0, role="meta", kind="meta", ts_utc=to_ts(started),
                  content_json=js({"augustSessionId": sid, "harness": harness, "augustHost": host, "batch": batch,
                                   "originalRawPath": path}), locator=f"sessions.id={sid}", **base)
        if isinstance(text, bytes):
            text = text.decode("utf-8", errors="replace")
        w.add(event_id=eid("augustDb", sid, tid), seq=seq + 1, native_id=uuid, ts_utc=to_ts(ts), role="user",
              kind="message", text=text,
              attachments=js([{"type": "image", "note": "image attached; not stored by the August build"}]) if has_image else None,
              source_flags=js({"augustAuthorClass": cls, "harness": harness, "augustHost": host,
                               "cleanedByAugustRules": bool(spans and spans != "[]")}),
              locator=f"turns.id={tid}", **base)
    w.close()
    print(f"[augustDb] {len(seen_sessions)} session copies, {len(rows)} prompt rows")


if __name__ == "__main__":
    main()
