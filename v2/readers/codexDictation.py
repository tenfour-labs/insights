"""Speech dictated into Codex -> events (product `codexDictation`).

Raw shape
- `macLive/codexTranscriptionHistory.jsonl` (`~/.codex/transcription-history.jsonl`): one line per
  dictation, `{"id", "createdAtMs", "text"}`. `text` is the transcript the app produced.
- `macLive/codexDictationHistory/<hash>/metadata.json` (`~/.codex/dictation-history/`): one folder per
  dictation with `{id, createdAtMs, mimeType, sizeBytes, status, surface, text}`. The folders in the
  lake hold no audio file (`sizeBytes` is 0), only this metadata.

- Both stores describe the same dictations (same `id`). Each id is emitted once, from the JSONL
  line when it has one, else from the metadata file. The metadata fields go to `content_json`; when
  the two texts differ the event gets `textDiffersInMetadata: true`. The choice list is in
  `warehouse/reports/codexDictationCopies.json`.
- Neither store names a thread, so all dictations sit in one session
  (`session_id = "transcriptionHistory:mac"`).
- The stores have no role field. Every entry is speech the person dictated, so rows get
  `role="user", kind="message"` and `source_flags.dictation = true`.
"""
import glob, json, os

from common import ROOT, EventWriter, eid, js, lake_rel, to_ts

PRODUCT = "codexDictation"
SNAP = os.path.join(ROOT, "lake/raw/20261110c/macLive")
JSONL = os.path.join(SNAP, "codexTranscriptionHistory.jsonl")
META_GLOB = os.path.join(SNAP, "codexDictationHistory", "*", "metadata.json")
REPORTS = os.path.join(ROOT, "warehouse/reports")
HOST = "mac"


def main():
    metas, other_files = {}, []
    for path in sorted(glob.glob(META_GLOB)):
        with open(path, encoding="utf-8") as fh:
            d = json.load(fh)
        metas[d.get("id")] = (path, d)
        folder = os.path.dirname(path)
        other_files += [lake_rel(os.path.join(folder, f)) for f in os.listdir(folder) if f != "metadata.json"]
    rel = lake_rel(JSONL)
    with open(JSONL, "rb") as fh:
        lines = [(n, raw) for n, raw in enumerate(fh, 1) if raw.strip()]
    sid = f"transcriptionHistory:{HOST}"
    base = dict(client=None, host=HOST, session_id=sid, is_subagent=False)
    w = EventWriter(PRODUCT)
    items, bad, copies = [], [], {}
    for n, raw in lines:
        try:
            r = json.loads(raw)
        except ValueError:
            r = None
        if not isinstance(r, dict):
            bad.append(f"{rel}:{n}")
            r = {"_raw": raw.decode("utf-8", "replace").rstrip("\r\n")}
        items.append((r.get("createdAtMs") or 0, rel, f"line:{n}", r))
    seen = {r.get("id") for _, _, _, r in items}
    for mid, (path, d) in metas.items():               # a dictation that only the metadata folder holds
        if mid not in seen:
            items.append((d.get("createdAtMs") or 0, lake_rel(path), "file", d))
    stamps = [t for t, _, _, _ in items if t]
    w.add(event_id=eid(PRODUCT, sid, "session"), seq=0, role="meta", kind="meta",
          ts_utc=to_ts(min(stamps)) if stamps else None, lake_path=rel, locator="session",
          content_json=js({"dictations": len(items), "jsonlLines": len(lines), "metadataFolders": len(metas),
                           "audioFilesInLake": len(other_files)}), **base)
    differ = 0
    for seq, (_, path, loc, r) in enumerate(items, 1):
        if "_raw" in r:
            w.add(event_id=eid(PRODUCT, sid, loc), seq=seq, role="meta", kind="meta", text=r["_raw"],
                  source_flags=js({"parseError": True}), lake_path=path, locator=loc, **base)
            continue
        mid = r.get("id")
        meta_path, meta = metas.get(mid, (None, None))
        flags = {"dictation": True}
        cands = [{"path": path, "records": 1, "relation": "chosen"}]
        if meta is not None and loc != "file":
            same = meta.get("text") == r.get("text")
            differ += not same
            if not same:
                flags["textDiffersInMetadata"] = True
            cands.append({"path": lake_rel(meta_path), "records": 1, "relation": "identical" if same else "differs"})
        for k in ("surface", "status", "mimeType"):
            v = (meta or r).get(k)
            if v is not None:
                flags[k] = v
        copies[str(mid)] = {"chosen": path, "candidates": cands}
        extra = {k: v for k, v in r.items() if k not in ("id", "createdAtMs", "text")}
        cj = dict(extra, **({"metadata": {k: v for k, v in meta.items() if k != "text" or v != r.get("text")},
                             "metadataPath": lake_rel(meta_path)} if meta is not None and loc != "file" else {}))
        text = r.get("text")
        w.add(event_id=eid(PRODUCT, sid, mid or loc), seq=seq, native_id=mid, ts_utc=to_ts(r.get("createdAtMs")),
              role="user", kind="message", text=text if isinstance(text, str) and text != "" else None,
              content_json=js(cj), source_flags=js(flags), lake_path=path, locator=loc, **base)
    total = w.close()
    os.makedirs(REPORTS, exist_ok=True)
    with open(os.path.join(REPORTS, "codexDictationCopies.json"), "w", encoding="utf-8") as fh:
        json.dump(copies, fh, indent=1)
    print(f"[{PRODUCT}] 1 session, {total} events, {len(items)} dictations; jsonl lines {len(lines)}, "
          f"metadata folders {len(metas)} (text differs: {differ}; only in metadata: {len(items) - len(lines)}); "
          f"non-metadata files in dictation folders: {len(other_files)}; unparsed lines: {len(bad)}")
    return total


if __name__ == "__main__":
    main()
