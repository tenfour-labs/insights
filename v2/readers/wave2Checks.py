"""Contract checks for the second batch of readers (snapshot 20261110c).

Run after the readers: `uv run python readers/wave2Checks.py`. It reads only the Parquet output and
the raw files that output points at, with small parsers written here (not the readers' code), and
writes `warehouse/reports/wave2Checks.json`.

Per product:
1. sessions, events by role and kind, user-role events, first and last timestamp;
2. duplicate `event_id` count (must be 0), sessions without exactly one `seq=0` meta event, sessions
   whose `seq` has gaps;
3. an independent count of user-role records in the winning raw files against the raw records that
   produced user-role events;
4. for 3 sessions picked at random (fixed seed; all sessions when a product has fewer): user
   message texts rebuilt from Parquet equal the raw text byte for byte. An empty raw string
   equals an empty `text` column.
"""
import collections, io, json, os, random, re, sqlite3, tarfile

import duckdb
import zstandard

from common import EVENTS_DIR, ROOT

LAKE = os.path.join(ROOT, "lake")
REPORTS = os.path.join(ROOT, "warehouse/reports")
SEED = 20261110
USER_TEXT_KINDS = ("message", "interrupt", "context_injection", "compaction_summary")
con = duckdb.connect()


def events(product, name=None):
    return f"read_parquet('{EVENTS_DIR}/product={product}/{name or '*'}{'-*' if name else ''}.parquet')"


def general(product, where="true"):
    src = f"(select * from {events(product)} where {where})"
    q = lambda sql: con.execute(sql).fetchall()
    out = {
        "sessions": q(f"select count(distinct session_id) from {src}")[0][0],
        "events": q(f"select count(*) from {src}")[0][0],
        "byRoleKind": {f"{r}/{k}": n for r, k, n in q(f"select role, kind, count(*) from {src} group by 1, 2 order by 3 desc")},
        "userRoleEvents": q(f"select count(*) from {src} where role = 'user'")[0][0],
        "firstTs": q(f"select cast(min(ts_utc) as varchar) from {src}")[0][0],
        "lastTs": q(f"select cast(max(ts_utc) as varchar) from {src}")[0][0],
        "duplicateEventIds": q(f"select count(*) - count(distinct event_id) from {events(product)}")[0][0],
        "sessionsWithoutOneSeq0Meta": q(f"""select count(*) from (select session_id, count(*) filter (where seq = 0 and
            role = 'meta' and kind = 'meta') n from {src} group by 1) where n <> 1""")[0][0],
        "sessionsWithSeqGaps": q(f"""select count(*) from (select session_id from {src} group by 1
            having max(seq) + 1 <> count(*) or min(seq) <> 0)""")[0][0],
        "subagentSessions": q(f"select count(distinct session_id) from {src} where is_subagent")[0][0],
        "replayedEvents": q(f"select count(*) from {src} where json_extract_string(source_flags, '$.replayed') = 'true'")[0][0],
    }
    return out


def user_texts(product, session, where="true"):
    rows = con.execute(f"""select text from {events(product)} where session_id = ? and role = 'user'
                           and kind in {USER_TEXT_KINDS} and {where} order by seq""", [session]).fetchall()
    return [r[0] or "" for r in rows]


def pick(ids):
    ids = sorted(ids)
    return ids if len(ids) <= 3 else random.Random(SEED).sample(ids, 3)


def compare(product, session, raw_texts, where="true"):
    got = user_texts(product, session, where)
    want = [t or "" for t in raw_texts]
    bad = sum(1 for a, b in zip(got, want) if a.encode("utf-8", "surrogatepass") != b.encode("utf-8", "surrogatepass"))
    return {"session": session[:13], "userMessages": len(want), "inParquet": len(got),
            "mismatched": bad + abs(len(got) - len(want))}


def tar_member(tar_rel, member):
    with open(os.path.join(LAKE, tar_rel), "rb") as fh, zstandard.ZstdDecompressor().stream_reader(fh) as stream:
        with tarfile.open(fileobj=stream, mode="r|") as tf:
            for m in tf:
                if m.name == member:
                    return tf.extractfile(m).read()
    raise FileNotFoundError(member)


def jsonl(data):
    for n, raw in enumerate(data.split(b"\n"), 1):
        if raw.strip():
            yield n, json.loads(raw)


def chosen_bytes(copies_entry):
    c = next(c for c in copies_entry["candidates"] if c["relation"] == "chosen")
    if c.get("member"):
        return tar_member(c["path"], c["member"])
    with open(os.path.join(LAKE, c["path"]), "rb") as fh:
        return fh.read()


def load(name):
    with open(os.path.join(REPORTS, name), encoding="utf-8") as fh:
        return json.load(fh)


# ------------------------------------------------------------------------------------------- products

def check_dsh():
    out = general("dsh")
    copies = load("dshCopies.json")
    unz = lambda b: zstandard.ZstdDecompressor().stream_reader(io.BytesIO(b)).read()
    raw_records = raw_user = 0
    texts = {}
    for sid, entry in copies.items():
        mine = []
        for n, rec in jsonl(unz(chosen_bytes(entry))):
            raw_records += 1
            t, d = rec.get("type"), rec.get("data") or {}
            if t == "user/message" and d.get("role") == "user":
                raw_user += 1
                parts = [b["text"] for b in d.get("content") or [] if b.get("type") == "text"]
                mine.append("\n".join(parts))
            elif t == "tool/result" and (d.get("message") or {}).get("role") == "user":
                raw_user += 1
        texts[sid] = mine
    out["rawFiles"], out["rawRecords"], out["rawUserRecords"] = len(copies), raw_records, raw_user
    out["rawRecordsWithEvent"] = con.execute(f"""select count(*) from (select distinct session_id,
        regexp_extract(locator, 'line:([0-9]+)', 1) from {events('dsh')})""").fetchone()[0]
    out["recordsWithUserRoleEvents"] = con.execute(f"""select count(*) from (select distinct session_id,
        regexp_extract(locator, 'line:([0-9]+)', 1) from {events('dsh')} where role = 'user')""").fetchone()[0]
    out["allUserMessageTexts"] = {"compared": sum(len(v) for v in texts.values()),
                                  "mismatched": sum(compare("dsh", s, v)["mismatched"] for s, v in texts.items())}
    out["byteCheck"] = [compare("dsh", s, texts[s]) for s in pick([s for s, v in texts.items() if v])]
    return out


def check_opencode():
    out = general("opencode")
    copies = load("opencodeTranscriptsCopies.json")
    raw_records = raw_user = 0
    texts = {}
    for sid, entry in copies.items():
        mine = []
        for n, rec in jsonl(chosen_bytes(entry)):
            raw_records += 1
            if rec.get("type") == "user":
                raw_user += 1
                mine.append(rec.get("content"))
        texts[sid] = mine
    out["rawFiles"], out["rawRecords"], out["rawUserRecords"] = len(copies), raw_records, raw_user
    out["eventsWithoutSessionEvent"] = out["events"] - out["sessions"]
    out["allUserMessageTexts"] = {"compared": sum(len(v) for v in texts.values()),
                                  "mismatched": sum(compare("opencode", s, v)["mismatched"] for s, v in texts.items())}
    out["byteCheck"] = [compare("opencode", s, texts[s]) for s in pick(texts)]
    return out


def check_opencode_history():
    out = general("opencodeHistory")
    entry = load("opencodeHistoryCopies.json")["promptHistory:mac"]
    inputs = [rec.get("input") for _, rec in jsonl(chosen_bytes(entry))]
    out["rawUserRecords"] = len(inputs)
    out["byteCheck"] = [compare("opencodeHistory", "promptHistory:mac", inputs)]
    return out


def check_codex_dictation():
    out = general("codexDictation")
    with open(os.path.join(LAKE, "raw/20261110c/macLive/codexTranscriptionHistory.jsonl"), "rb") as fh:
        rows = sorted((rec.get("createdAtMs") or 0, rec.get("text")) for _, rec in jsonl(fh.read()))
    out["rawUserRecords"] = len(rows)
    out["byteCheck"] = [compare("codexDictation", "transcriptionHistory:mac", [t for _, t in rows])]
    return out


def check_codex_extras():
    out = general("codexExtras")
    rows = con.execute(f"""select session_id, lake_path, locator, text, role from {events('codexExtras')}
                           where kind <> 'meta' order by session_id, seq""").fetchall()
    bad = files = voice = 0
    with open(os.path.join(LAKE, "raw/20261110c/macLive/codexRealtimeVoiceContinuity.json"), encoding="utf-8") as fh:
        threads = json.load(fh)["threads"]
    for sid, path, loc, text, role in rows:
        if loc == "file":
            files += 1
            with open(os.path.join(LAKE, path), "rb") as fh:
                bad += fh.read() != (text or "").encode("utf-8")
        else:
            m = re.match(r"threads\.(.+)\.items\[(\d+)\]$", loc)
            item = threads[m.group(1)]["items"][int(m.group(2))]
            voice += 1
            bad += item["text"] != text or item["role"] != role
    out["rawUserRecords"] = files + sum(1 for r in rows if r[2] != "file" and r[4] == "user")
    out["allTexts"] = {"filesCompared": files, "voiceTurnsCompared": voice, "mismatched": bad}
    return out


def check_saved_transcripts():
    where = "lake_path like 'raw/20261110c/%'"
    out = general("savedTranscript", where)
    rows = con.execute(f"""select session_id, lake_path, string_agg(coalesce(text, ''), '' order by seq)
                           from {events('savedTranscript')} where {where} and seq > 0 group by 1, 2""").fetchall()
    bad = 0
    for sid, path, text in rows:
        with open(os.path.join(LAKE, path), "rb") as fh:
            bad += fh.read() != text.encode("utf-8")
    out["filesRebuiltFromEvents"] = {"compared": len(rows), "mismatched": bad}
    out["rawUserRecords"] = 0
    return out


def check_vmlx():
    out = general("vmlx")
    db = sqlite3.connect(f"file:{os.path.join(LAKE, 'raw/20261110c/macLive/vmlxChats.sqlite')}?mode=ro&immutable=1", uri=True)
    out["rawRecords"] = db.execute("select count(*) from messages").fetchone()[0]
    out["rawUserRecords"] = db.execute("select count(*) from messages where role = 'user'").fetchone()[0]
    out["byteCheck"] = [compare("vmlx", cid, [r[0] for r in db.execute(
        "select content from messages where chat_id = ? and role = 'user' order by timestamp, rowid", [cid])])
        for (cid,) in db.execute("select id from chats")]
    return out


def check_omnigent():
    out = general("omnigentHistory")
    with open(os.path.join(LAKE, "raw/20261110c/macLive/omnigentHistory"), encoding="utf-8", newline="") as fh:
        raw = fh.read()
    entries = ["\n".join(line[1:] for line in block.split("\n")) for block in
               re.findall(r"^# [^\n]*\n((?:\+[^\n]*(?:\n|$))+)", raw, re.M)]
    entries = [e[:-1] if e.endswith("\n") else e for e in entries]       # the block's closing line break
    out["rawUserRecords"] = len(entries)
    out["byteCheck"] = [compare("omnigentHistory", "history:mac", entries)]
    return out


def check_token_dashboard():
    out = general("tokenDashboard")
    db = sqlite3.connect("file:" + os.path.join(
        LAKE, "raw/20261110c/archives/agentCleanup20261011SessionHistory/token-dashboard.db") + "?mode=ro&immutable=1", uri=True)
    known = {r[0] for r in con.execute(f"""select distinct native_id from read_parquet(['{EVENTS_DIR}/product=claudeCode/*.parquet',
        '{EVENTS_DIR}/product=cowork/*.parquet', '{EVENTS_DIR}/product=claudeCodeCloud/*.parquet'], union_by_name=true)
        where native_id is not null""").fetchall()}
    rows = db.execute("select uuid, session_id, is_sidechain, agent_id, prompt_text from messages where prompt_text is not null "
                      "order by timestamp, rowid").fetchall()
    missing = [r for r in rows if r[0] not in known]
    out["rawPromptRows"], out["rawPromptRowsNotInLake"] = len(rows), len(missing)
    out["userRoleEventsClaudeCode"] = con.execute(f"""select count(*) from {events('tokenDashboard')} where role = 'user'
        and json_extract_string(source_flags, '$.harness') = 'claudeCode'""").fetchone()[0]
    by = collections.defaultdict(list)
    for uuid, sid, side, agent, text in missing:
        by[f"{sid}/agent-{agent}" if side else sid].append(text)
    out["allUserMessageTexts"] = {"compared": len(missing),
                                  "mismatched": sum(compare("tokenDashboard", s, v)["mismatched"] for s, v in by.items())}
    out["byteCheck"] = [compare("tokenDashboard", s, by[s]) for s in pick(by)]
    return out


def main():
    checks = {"dsh": check_dsh, "opencode": check_opencode, "opencodeHistory": check_opencode_history,
              "codexDictation": check_codex_dictation, "codexExtras": check_codex_extras,
              "savedTranscript(20261110c files)": check_saved_transcripts, "vmlx": check_vmlx,
              "omnigentHistory": check_omnigent, "tokenDashboard": check_token_dashboard}
    report = {}
    for name, fn in checks.items():
        report[name] = fn()
        r = report[name]
        print(f"[{name}] sessions {r['sessions']}, events {r['events']}, user-role {r['userRoleEvents']}, "
              f"dup ids {r['duplicateEventIds']}, {r['firstTs']} .. {r['lastTs']}", flush=True)
    os.makedirs(REPORTS, exist_ok=True)
    with open(os.path.join(REPORTS, "wave2Checks.json"), "w", encoding="utf-8") as fh:
        json.dump(report, fh, indent=1)
    return report


if __name__ == "__main__":
    main()
