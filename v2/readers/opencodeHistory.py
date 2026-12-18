"""OpenCode typed-prompt history (`~/.local/state/opencode/prompt-history.jsonl`) -> events
(product `opencodeHistory`).

Raw shape: one line per prompt as entered at the OpenCode prompt box:
`{"input": "...", "parts": [...], "mode": "normal"}`. `input` is the prompt as the box showed it. A
large paste or an attached file shows there as a placeholder ("[Pasted ~347 lines]", "[Image 1]");
`parts` then holds the pasted text or the file, with `source.text` giving the placeholder and its
position in `input`.

- The file has no session id and no timestamp, so the whole file is one session
  (`session_id = "promptHistory:mac"`) and `ts_utc` is empty. The file's last-modified time from the
  lake manifest is in the session event.
- The file has no role field. Every line is a prompt entered by the person at the prompt box, so
  rows get `role="user", kind="message"`. `text` is `input`, unmodified. `parts` goes to
  `content_json`. A file part's base64 data is not copied: `attachments` lists it with its size and
  the SHA-256 of the data URL, and the bytes stay in the lake at `locator`.
- Copies (rule 9): the 2026-08-19 backup
  `raw/20261110/augustStaging/corpusStaging/x10/AgentOps-2026-08-19/context-dotfiles.tar.zst` holds
  an earlier copy of the file (`.local/state/opencode/prompt-history.jsonl`). It is read straight
  from the archive stream. The copy with the most lines wins (the live file before the archive
  member on a tie); `warehouse/reports/opencodeHistoryCopies.json` says how the other copy relates
  to it. For an archive member, `lake_path` is the archive and `locator` is `<member>:line:N`.
"""
import hashlib, json, os, tarfile

import zstandard

from common import ROOT, EventWriter, eid, js, lake_rel

PRODUCT = "opencodeHistory"
PATH = os.path.join(ROOT, "lake/raw/20261110c/macLive/opencodePromptHistory.jsonl")
TAR = os.path.join(ROOT, "lake/raw/20261110/augustStaging/corpusStaging/x10/AgentOps-2026-08-19/context-dotfiles.tar.zst")
TAR_MEMBER = ".local/state/opencode/prompt-history.jsonl"
MANIFEST = os.path.join(ROOT, "lake/manifest/files20261110c.jsonl")
REPORTS = os.path.join(ROOT, "warehouse/reports")
HOST = "mac"


def manifest_entry(rel):
    with open(MANIFEST, encoding="utf-8") as fh:
        for line in fh:
            r = json.loads(line)
            if r.get("lakePath") == rel:
                return r
    return {}


def tar_member(path, name):
    """Bytes of one regular member, or None. The archive is streamed, not unpacked."""
    with open(path, "rb") as fh, zstandard.ZstdDecompressor().stream_reader(fh) as stream:
        with tarfile.open(fileobj=stream, mode="r|") as tf:
            for m in tf:
                if m.isfile() and m.name.removeprefix("./") == name:
                    return tf.extractfile(m).read()
    return None


def slim_parts(parts):
    """-> (parts without base64 payloads, attachments list)."""
    out, att = [], []
    for p in parts or []:
        if not isinstance(p, dict):
            out.append(p)
            continue
        src = p.get("source") if isinstance(p.get("source"), dict) else {}
        placeholder = (src.get("text") or {}).get("value") if isinstance(src.get("text"), dict) else None
        if isinstance(p.get("url"), str) and p["url"].startswith("data:"):
            a = {"type": "file", "mime": p.get("mime"), "name": p.get("filename"), "path": src.get("path"),
                 "placeholder": placeholder, "dataUrlChars": len(p["url"]),
                 "dataUrlSha256": hashlib.sha256(p["url"].encode()).hexdigest()}
            att.append(a)
            out.append(dict(p, url=None, urlOmitted={"dataUrlChars": a["dataUrlChars"], "dataUrlSha256": a["dataUrlSha256"]}))
        else:
            if p.get("type") == "text" and isinstance(p.get("text"), str):
                att.append({"type": "pastedText", "placeholder": placeholder, "chars": len(p["text"])})
            elif p.get("type") != "text":
                att.append({"type": p.get("type"), "mime": p.get("mime"), "name": p.get("filename"),
                            "path": src.get("path"), "placeholder": placeholder})
            out.append(p)
    return out, att


def main():
    lines = lambda data: [(n, raw) for n, raw in enumerate(data.split(b"\n"), 1) if raw.strip()]
    with open(PATH, "rb") as fh:
        cands = [dict(rel=lake_rel(PATH), member=None, rows=lines(fh.read()))]
    old = tar_member(TAR, TAR_MEMBER) if os.path.exists(TAR) else None
    if old is not None:
        cands.append(dict(rel=lake_rel(TAR), member=TAR_MEMBER, rows=lines(old)))
    cands.sort(key=lambda c: (-len(c["rows"]), c["member"] is not None))
    win, top = cands[0], [raw for _, raw in cands[0]["rows"]]
    listed = []
    for c in cands:
        h = [raw for _, raw in c["rows"]]
        listed.append({"path": c["rel"], **({"member": c["member"]} if c["member"] else {}), "records": len(h),
                       "relation": "chosen" if c is win else "identical" if h == top else
                       "prefix" if top[:len(h)] == h else "notPrefix"})
    rel, rows = win["rel"], win["rows"]
    where = f"{win['member']}:" if win["member"] else ""
    sid = f"promptHistory:{HOST}"
    entry = manifest_entry(rel)
    base = dict(client="cli", host=HOST, session_id=sid, is_subagent=False, lake_path=rel)
    w = EventWriter(PRODUCT)
    w.add(event_id=eid(PRODUCT, sid, "session"), seq=0, role="meta", kind="meta",
          content_json=js({"prompts": len(rows), "originPath": entry.get("originPath"),
                           "fileMtimeUtc": entry.get("mtimeUtc"), "hasTimestamps": False,
                           "copiesInLake": len(cands)}), locator="session", **base)
    bad, with_parts = [], 0
    for seq, (n, raw) in enumerate(rows, 1):
        loc = f"line:{n}"
        at = where + loc
        try:
            r = json.loads(raw)
        except ValueError:
            r = None
        if not isinstance(r, dict):
            bad.append(f"{rel}:{n}")
            w.add(event_id=eid(PRODUCT, sid, loc), seq=seq, role="meta", kind="meta",
                  text=raw.decode("utf-8", "replace").rstrip("\r\n"), source_flags=js({"parseError": True}),
                  locator=at, **base)
            continue
        parts, att = slim_parts(r.get("parts"))
        with_parts += bool(parts)
        extra = {k: v for k, v in r.items() if k not in ("input", "parts", "mode")}
        text = r.get("input")
        w.add(event_id=eid(PRODUCT, sid, loc), seq=seq, role="user", kind="message",
              text=text if isinstance(text, str) and text != "" else None,
              content_json=js({"parts": parts, **extra}) if parts or extra else None, attachments=js(att),
              source_flags=js({"mode": r.get("mode")} if r.get("mode") is not None else None), locator=at, **base)
    total = w.close()
    os.makedirs(REPORTS, exist_ok=True)
    with open(os.path.join(REPORTS, "opencodeHistoryCopies.json"), "w", encoding="utf-8") as fh:
        json.dump({sid: {"chosen": rel, "candidates": listed}}, fh, indent=1)
    print(f"[{PRODUCT}] 1 session, {total} events, {len(rows)} prompts ({with_parts} with parts); "
          f"unparsed lines: {len(bad)}; copies: {[(c['records'], c['relation']) for c in listed]}")
    return total


if __name__ == "__main__":
    main()
