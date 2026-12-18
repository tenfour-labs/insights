"""Hand-saved transcripts (Markdown exports and Kimi zips) -> events.

Raw shape: `savedTranscripts/*.md` are chats that a person or an assistant exported
by hand, each with its own layout; `savedTranscripts/*.zip` are Kimi project
downloads (source code, no conversation). None is a machine log, so every event
carries `source_flags.handSaved = true`.

One file = one session (session_id = file name without extension).

Markdown with speaker turns: a speaker marker is a line `## User` / `## Assistant`,
`## Message N — User`, or `**User**` / `**User:**` (text may follow on the same
line). The transcript region runs from the first marker to the first level-1
heading after it, or to the first level-2 heading written in capitals (an export
section such as "RESUMPTION CHECKLIST"). Inside the region, `#`-headings that name
a turn (`### Turn 3 — ...`, `## Message 4 — ...`) also end the previous message.
Each message's `text` is the exact substring between its marker and the next
boundary; the marker line and any turn heading go to `source_flags.marker`. The
part before the first marker and the part after the region are `meta` events, so
the file can be rebuilt byte for byte from the events.

Markdown without speaker markers: one `meta` event with the whole text.
Zip: one `meta` event per text member (`text` = member content); binary members are
listed as attachments on the session event.

Two more folders from snapshot 20261110c are read the same way:
- `savedTranscripts/crossAgent/<vendor>/<year>/<month>/<day>/*.md`: conversations that the
  export-to-crossagent skill wrote out as Markdown (a structured synthesis, no speaker turns).
  These get `source_flags.exportedBySkill = true` and `client` = the tool the conversation came
  from (folder openAI -> chatgpt, anthropic -> claude, xAI -> grok). The export time in the file
  name is the session event's `ts_utc`. The skill's own files (`.export-to-crossagent/`) are not read.
- `savedTranscripts/inboxTranscripts/*`: hand-saved files from the scratch inbox.
A file whose bytes equal a file already read is a copy (rule 9): it is listed as a candidate in
`savedTranscriptsCopies.json` and not emitted again.
"""
import glob, hashlib, json, os, re, zipfile
from collections import Counter

from common import RAW, ROOT, EventWriter, eid, js, lake_rel, to_ts

PRODUCT = "savedTranscript"
BASE = os.path.join(RAW, "savedTranscripts")
REPORTS = os.path.join(os.path.expanduser("~"), "data/aiCorpus/warehouse/reports")
SPEAKER = re.compile(r"^(?:#{2,3} (?:Message \d+ — )?(User|Assistant)[ \t]*$|\*\*(User|Assistant):?\*\*:?[ \t]?)", re.M)
TURN = re.compile(r"^#{2,3} (?:Turn|Message) \d+\b.*$", re.M)
REGION_END = re.compile(r"^(?:# .*|## [A-Z][A-Z0-9 ,'()&/-]+)$", re.M)
FLAGS = {"handSaved": True}
BASE_C = os.path.join(ROOT, "lake/raw/20261110c/savedTranscripts")
CROSS_CLIENT = {"openAI": "chatgpt", "anthropic": "claude", "xAI": "grok"}
EXPORT_STAMP = re.compile(r"(\d{4}-\d\d-\d\d)_(\d\d)-(\d\d)-(\d\d)-(\d{6})([+-]\d\d)(\d\d)$")


def sources():
    """-> [(path, flags, client, extra facts for the session event, ts)] in reading order."""
    out = [(p, FLAGS, None, {}, None) for p in sorted(glob.glob(os.path.join(BASE, "*")))]
    for p in sorted(glob.glob(os.path.join(BASE_C, "crossAgent", "*", "[0-9]" * 4, "*", "*", "*.md"))):
        vendor, year, month, day = os.path.relpath(p, os.path.join(BASE_C, "crossAgent")).split(os.sep)[:4]
        m = EXPORT_STAMP.search(os.path.splitext(os.path.basename(p))[0])
        stamp = f"{m[1]}T{m[2]}:{m[3]}:{m[4]}.{m[5]}{m[6]}:{m[7]}" if m else None
        out.append((p, dict(FLAGS, exportedBySkill=True), CROSS_CLIENT.get(vendor, vendor.lower()),
                    {"vendorFolder": vendor, "dateFolder": f"{year}/{month}/{day}", "exportedAt": stamp}, to_ts(stamp)))
    out += [(p, FLAGS, None, {}, None) for p in sorted(glob.glob(os.path.join(BASE_C, "inboxTranscripts", "*")))]
    return out


def segment(text):
    """-> (preamble, [(role, marker, body, start)], trailer, trailer_start) or None when no speaker marker."""
    first = SPEAKER.search(text)
    if not first:
        return None
    end_m = REGION_END.search(text, first.end())
    end = end_m.start() if end_m else len(text)
    markers = [m for m in SPEAKER.finditer(text, first.start(), end)]
    turns = [m for m in TURN.finditer(text, first.start(), end)]
    # a turn heading belongs to the marker that follows it
    msgs = []
    for i, m in enumerate(markers):
        nxt = markers[i + 1].start() if i + 1 < len(markers) else end
        cut = min([t.start() for t in turns if m.end() <= t.start() < nxt] + [nxt])
        msgs.append([(m.group(1) or m.group(2)).lower(), m.group(0), m.end(), cut])
    out = []
    for i, (role, marker, b0, b1) in enumerate(msgs):
        prev_end = msgs[i - 1][3] if i else first.start()
        head = text[prev_end:b0]                    # turn heading, blank lines, and the marker itself
        out.append((role, head, text[b0:b1], b0))
    return text[:first.start()], out, text[msgs[-1][3]:end] + text[end:], msgs[-1][3]


def main():
    w = EventWriter(PRODUCT)
    stats, copies, report, seen = Counter(), {}, {}, {}
    for path, flags, client, facts, ts in sources():
        name = os.path.basename(path)
        sid, ext = os.path.splitext(name)
        rel = lake_rel(path)
        raw = open(path, "rb").read()
        base = dict(client=client, host="mac", session_id=sid, is_subagent=False, lake_path=rel)
        info = {"file": name, "bytes": len(raw), "sha256": hashlib.sha256(raw).hexdigest(), **facts}
        if info["sha256"] in seen:                     # same bytes as a file already read: a copy, not a new session
            copies[seen[info["sha256"]]]["candidates"].append({"path": rel, "records": 1, "relation": "identical"})
            stats["identicalCopiesNotEmitted"] += 1
            continue
        seen[info["sha256"]] = sid
        copies[sid] = {"candidates": [{"path": rel, "records": 1}], "chosen": rel}
        if ext == ".md":
            text = raw.decode("utf-8")
            title_m = re.search(r"^# (.+)$", text, re.M)
            title = title_m.group(1).strip() if title_m else None
            seg = segment(text)
            info["speakerTurns"] = bool(seg)
            w.add(event_id=eid(PRODUCT, sid, "meta"), seq=0, role="meta", kind="meta", session_title=title, ts_utc=ts,
                  content_json=js(info), source_flags=js(flags), on_main_path=True, locator="file", **base)
            if not seg:
                w.add(event_id=eid(PRODUCT, sid, "whole"), seq=1, role="meta", kind="meta", session_title=title,
                      text=text, source_flags=js(flags), on_main_path=True, locator="chars:0", **base)
                stats["wholeFileMeta"] += 1
                report[name] = {"turns": 0}
                continue
            pre, msgs, trailer, t0 = seg
            seq = 1
            w.add(event_id=eid(PRODUCT, sid, "preamble"), seq=seq, role="meta", kind="meta", session_title=title,
                  text=pre, source_flags=js(dict(flags, part="preamble")), on_main_path=True, locator="chars:0", **base)
            for i, (role, head, body, start) in enumerate(msgs):
                seq += 1
                stats[f"{role}:message"] += 1
                w.add(event_id=eid(PRODUCT, sid, "turn", i), seq=seq, role=role, kind="message", session_title=title,
                      text=body, source_flags=js(dict(flags, marker=head)), on_main_path=True,
                      locator=f"chars:{start}", **base)
            seq += 1
            w.add(event_id=eid(PRODUCT, sid, "trailer"), seq=seq, role="meta", kind="meta", session_title=title,
                  text=trailer, source_flags=js(dict(flags, part="trailer")), on_main_path=True,
                  locator=f"chars:{t0}", **base)
            rebuilt = pre + "".join(h + b for _, h, b, _ in msgs) + trailer
            assert rebuilt == text, f"{name}: segments do not rebuild the file"
            report[name] = {"turns": len(msgs), "user": sum(1 for m in msgs if m[0] == "user"),
                            "assistant": sum(1 for m in msgs if m[0] == "assistant")}
        elif ext == ".zip":
            z = zipfile.ZipFile(path)
            members = z.infolist()
            binaries, seq = [], 0
            texts = []
            for m in members:
                if m.is_dir():
                    continue
                data = z.read(m)
                try:
                    texts.append((m, data.decode("utf-8")))
                except UnicodeDecodeError:
                    binaries.append({"name": m.filename, "bytes": m.file_size, "crc": m.CRC,
                                     "sha256": hashlib.sha256(data).hexdigest()})
            info["members"] = len(members)
            w.add(event_id=eid(PRODUCT, sid, "meta"), seq=0, role="meta", kind="meta", session_title=name,
                  content_json=js(info), attachments=js(binaries), source_flags=js(dict(flags, archive="zip")),
                  on_main_path=True, locator="zip", **base)
            for m, t in texts:
                seq += 1
                stats["zipTextMember"] += 1
                w.add(event_id=eid(PRODUCT, sid, m.filename), seq=seq, role="meta", kind="meta", session_title=name,
                      text=t, content_json=js({"name": m.filename, "bytes": m.file_size, "modified": list(m.date_time)}),
                      source_flags=js(dict(flags, archive="zip")), on_main_path=True, locator=f"zip:{m.filename}",
                      **base)
            report[name] = {"textMembers": len(texts), "binaryMembers": len(binaries)}
        else:
            stats[f"skippedExtension:{ext}"] += 1
    total = w.close()
    os.makedirs(REPORTS, exist_ok=True)
    json.dump(copies, open(os.path.join(REPORTS, "savedTranscriptsCopies.json"), "w"), indent=1)
    summary = {"sessions": len(copies), "events": total, "stats": dict(stats), "files": report}
    json.dump(summary, open(os.path.join(REPORTS, "savedTranscriptsReaderStats.json"), "w"), indent=1)
    print(json.dumps(summary, indent=1))
    return total


if __name__ == "__main__":
    main()
