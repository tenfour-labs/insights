"""Omnigent typed-prompt history (`~/.omnigent_history`) -> events (product `omnigentHistory`).

Raw shape: the history file that a prompt_toolkit input box writes. Each entry is a blank line, a
comment line with the local time (`# 2026-08-16 12:29:29.010448`), then the entry's lines, each
prefixed with `+`:

    # 2026-08-16 12:39:34.677569
    +first line of the prompt
    +
    +third line

- An entry's text is its lines without the `+` prefix, joined with newlines (what the input box
  gives back when the entry is recalled). Nothing else is changed.
- The file has no session id, so the whole file is one session (`session_id = "history:mac"`).
- The file has no role field. Every entry was submitted at the tool's prompt box, so rows get
  `role="user", kind="message"`.
- The time has no zone. It is the Mac's local clock, read here as America/Denver
  (`source_flags.tsAssumedZone`).
- Any other line (not blank, not a `# ` comment, not `+`) is kept as a meta event.
"""
import json, os
from datetime import datetime
from zoneinfo import ZoneInfo

from common import ROOT, EventWriter, eid, js, lake_rel, to_ts

PRODUCT = "omnigentHistory"
PATH = os.path.join(ROOT, "lake/raw/20261110c/macLive/omnigentHistory")
REPORTS = os.path.join(ROOT, "warehouse/reports")
ZONE = "America/Denver"


def local_ts(stamp):
    try:
        return to_ts(datetime.fromisoformat(stamp).replace(tzinfo=ZoneInfo(ZONE)).isoformat())
    except (ValueError, TypeError):
        return None


def entries(path):
    """-> [(kind, first line number, stamp, text)]; kind is "entry" or "other"."""
    out, cur, start, stamp = [], None, None, None
    with open(path, encoding="utf-8", newline="") as fh:
        lines = fh.read().split("\n")
    for n, line in enumerate(lines, 1):
        if line.startswith("+"):
            if cur is None:
                cur, start = [], n
            cur.append(line[1:])
            continue
        if cur is not None:
            out.append(("entry", start, stamp, "\n".join(cur)))
            cur, stamp = None, None
        if line.startswith("# "):
            stamp = line[2:]
        elif line.strip():
            out.append(("other", n, None, line))
    if cur is not None:
        out.append(("entry", start, stamp, "\n".join(cur)))
    return out


def main():
    rel = lake_rel(PATH)
    rows = entries(PATH)
    sid = "history:mac"
    base = dict(client="cli", host="mac", session_id=sid, is_subagent=False, lake_path=rel)
    stamps = [t for t in (local_ts(s) for _, _, s, _ in rows) if t is not None]
    w = EventWriter(PRODUCT)
    w.add(event_id=eid(PRODUCT, sid, "session"), seq=0, role="meta", kind="meta", ts_utc=min(stamps) if stamps else None,
          content_json=js({"entries": sum(1 for r in rows if r[0] == "entry"), "otherLines": sum(1 for r in rows if r[0] == "other"),
                           "originPath": "~/.omnigent_history", "format": "prompt_toolkit FileHistory"}),
          locator="session", **base)
    for seq, (kind, n, stamp, text) in enumerate(rows, 1):
        loc = f"line:{n}"
        if kind == "other":
            w.add(event_id=eid(PRODUCT, sid, loc), seq=seq, role="meta", kind="meta", text=text,
                  source_flags=js({"unknownLine": True}), locator=loc, **base)
            continue
        w.add(event_id=eid(PRODUCT, sid, loc), seq=seq, ts_utc=local_ts(stamp), role="user", kind="message",
              text=text if text != "" else None, source_flags=js({"tsLocal": stamp, "tsAssumedZone": ZONE}),
              locator=loc, **base)
    total = w.close()
    os.makedirs(REPORTS, exist_ok=True)
    with open(os.path.join(REPORTS, "omnigentHistoryCopies.json"), "w", encoding="utf-8") as fh:
        json.dump({sid: {"chosen": rel, "candidates": [{"path": rel, "records": len(rows), "relation": "chosen"}]}},
                  fh, indent=1)
    print(f"[{PRODUCT}] 1 session, {total} events, {sum(1 for r in rows if r[0] == 'entry')} entries, "
          f"{sum(1 for r in rows if r[0] == 'other')} other lines")
    return total


if __name__ == "__main__":
    main()
