"""Contract checks for the four Claude Code family products.

Run after the readers: `uv run python readers/claudeCodeChecks.py`. It reads only the Parquet
output and the raw files that output points at, with small parsers written here (not the readers' code),
and writes `warehouse/reports/claudeCodeChecks.json`.

Per product:
1. sessions, events by role and kind, first and last timestamp;
2. duplicate `event_id` count (must be 0), one `seq=0` event per session, `seq` without gaps;
3. raw records in the winning files against the events written: every raw record has at least
   one event, and the raw user-role records equal the records that produced user-role events;
4. three sessions picked at random (fixed seed): user message texts rebuilt from Parquet equal the
   raw text byte for byte.
"""
import collections, glob, json, os, random, sys

import duckdb

from common import EVENTS_DIR, ROOT

LAKE = os.path.join(ROOT, "lake")
REPORTS = os.path.join(ROOT, "warehouse/reports")
PRODUCTS = ("claudeCode", "cowork", "claudeCodeCloud", "claudeCodeHistory")
USER_TEXT_KINDS = ("message", "interrupt", "context_injection", "compaction_summary")
SEED = 20261110


def raw_jsonl(path):
    with open(os.path.join(LAKE, path), "rb") as fh:
        for n, raw in enumerate(fh, 1):
            if raw.strip():
                try:
                    yield n, json.loads(raw)
                except ValueError:
                    yield n, None


def user_text(rec):
    """Text a raw user record should give: the string, or its text blocks joined by one newline.
    None when the record holds no text, image, or file block (tool results only)."""
    msg = rec.get("message") if isinstance(rec, dict) else None
    if not isinstance(msg, dict) or msg.get("role") != "user":
        return None
    c = msg.get("content")
    if isinstance(c, str):
        return c
    if not isinstance(c, list):
        return None
    rest = [b for b in c if not (isinstance(b, dict) and b.get("type") == "tool_result")]
    if not rest:
        return None
    texts = [b["text"] for b in rest if isinstance(b, dict) and b.get("type") == "text"]
    return "\n".join(texts) if texts else ""


def is_user(rec):
    return isinstance(rec, dict) and rec.get("type") == "user" and isinstance(rec.get("message"), dict) \
        and (rec["message"].get("role") or "user") == "user"


def check(db, product):
    src = f"read_parquet('{EVENTS_DIR}/product={product}/*.parquet')"
    q = lambda sql: db.execute(sql.replace("EV", src)).fetchall()
    out = {}
    out["sessions"], out["events"], first, last = q(
        "select count(distinct session_id), count(*), min(ts_utc)::varchar, max(ts_utc)::varchar from EV")[0]
    out["firstTs"], out["lastTs"] = str(first), str(last)
    out["byRoleKind"] = {f"{r}/{k}": n for r, k, n in q("select role, kind, count(*) from EV group by 1,2 order by 3 desc")}
    out["byHost"] = {str(h): n for h, n in q("select host, count(distinct session_id) from EV group by 1 order by 2 desc")}
    out["subagentSessions"] = q("select count(distinct session_id) from EV where is_subagent and seq = 0")[0][0]
    out["subagentSessionsWithoutParentInTable"] = q(
        "select count(*) from EV where seq = 0 and is_subagent and parent_session_id not in "
        "(select distinct session_id from EV)")[0][0]
    out["duplicateEventIds"] = q("select count(*) from (select event_id from EV group by 1 having count(*) > 1)")[0][0]
    out["sessionsWithoutOneSeq0"] = q(
        "select count(*) from (select session_id from EV group by 1 having sum((seq = 0)::int) <> 1)")[0][0]
    out["sessionsWithSeqGaps"] = q(
        "select count(*) from (select session_id from EV group by 1 having max(seq) + 1 <> count(*))")[0][0]
    out["replayed"] = {f"{r}/{k}": n for r, k, n in q(
        "select role, kind, count(*) from EV where source_flags like '%\"replayed\":true%' group by 1,2 order by 3 desc")}
    out["replayedTotal"] = sum(out["replayed"].values())
    out["userRoleEvents"] = q("select count(*) from EV where role = 'user'")[0][0]
    rng = random.Random(SEED)

    if product in ("claudeCode", "cowork"):
        files = [r[0] for r in q("select distinct lake_path from EV where locator like 'line:%' order by 1")]
        got = collections.defaultdict(set)
        for path, line in q("select distinct lake_path, cast(split_part(split_part(locator, '#', 1), ':', 2) as int) "
                            "from EV where locator like 'line:%'"):
            got[path].add(line)
        user_lines = collections.defaultdict(set)
        for path, line in q("select distinct lake_path, cast(split_part(split_part(locator, '#', 1), ':', 2) as int) "
                            "from EV where locator like 'line:%' and role = 'user'"):
            user_lines[path].add(line)
        texts = collections.defaultdict(dict)               # every user message text, for the full byte check
        for path, line, text in q("select lake_path, cast(split_part(split_part(locator, '#', 1), ':', 2) as int), "
                                  f"text from EV where role = 'user' and kind in {USER_TEXT_KINDS}"):
            texts[path][line] = text
        raw_records = raw_users = missing = user_gap = compared = differ = 0
        for path in files:
            for n, rec in raw_jsonl(path):
                raw_records += 1
                missing += n not in got[path]
                if is_user(rec):
                    raw_users += 1
                    user_gap += n not in user_lines[path]
                    want = user_text(rec)
                    if want is not None:
                        compared += 1
                        have = texts[path].get(n)
                        differ += (have or "").encode("utf-8", "surrogatepass") != want.encode("utf-8", "surrogatepass")
        out["allUserMessageTexts"] = {"compared": compared, "mismatched": differ}
        out["rawFiles"], out["rawRecords"] = len(files), raw_records
        out["rawRecordsWithoutEvent"] = missing
        out["rawUserRecords"] = raw_users
        out["recordsWithUserRoleEvents"] = sum(len(v) for v in user_lines.values())
        out["rawUserRecordsWithoutUserEvent"] = user_gap
        # byte check: three random sessions that hold user messages
        pool = [r[0] for r in q("select distinct session_id from EV where role = 'user' and kind <> 'tool_result' "
                                "and not is_subagent order by 1")]      # sessions a person can type into
        sample, results = rng.sample(pool, min(3, len(pool))), []
        for sid in sample:
            rows = db.execute(f"select lake_path, cast(split_part(split_part(locator, '#', 1), ':', 2) as int), text "
                              f"from {src} where session_id = ? and role = 'user' and kind in {USER_TEXT_KINDS} "
                              f"order by seq", [sid]).fetchall()
            mine = collections.defaultdict(dict)
            for path, line, text in rows:
                mine[path][line] = text
            paths = [r[0] for r in db.execute(f"select distinct lake_path from {src} where session_id = ? and "
                                              f"locator like 'line:%'", [sid]).fetchall()]
            compared = mismatched = 0
            for path in paths:
                for n, rec in raw_jsonl(path):
                    want = user_text(rec) if is_user(rec) else None
                    if want is None:
                        mismatched += n in mine[path]
                        continue
                    have = mine[path].get(n)
                    compared += 1
                    if want == "" and have is None:        # image-only message: no text on either side
                        continue
                    mismatched += have is None or have.encode("utf-8", "surrogatepass") != \
                        want.encode("utf-8", "surrogatepass")
            results.append({"session": sid[:13], "rawFiles": len(paths), "userMessages": compared,
                            "mismatched": mismatched})
        out["byteCheck"] = results

    elif product == "claudeCodeHistory":
        files = [r[0] for r in q("select distinct lake_path from EV")]
        raw = {p: dict(raw_jsonl(p)) for p in files}
        out["rawUserRecords"] = sum(len(v) for v in raw.values())
        out["rawRecords"] = out["rawUserRecords"]
        pool = [r[0] for r in q("select distinct session_id from EV where role = 'user' order by 1")]
        results = []
        for sid in rng.sample(pool, min(3, len(pool))):
            rows = db.execute(f"select lake_path, cast(split_part(locator, ':', 2) as int), text from {src} "
                              f"where session_id = ? and role = 'user' order by seq", [sid]).fetchall()
            want = [(p, n, r["display"]) for p in files for n, r in raw[p].items() if r.get("sessionId") == sid]
            bad = sum(1 for a, b in zip(sorted(rows), sorted(want)) if a[2].encode() != b[2].encode())
            results.append({"session": sid[:13], "userMessages": len(want),
                            "mismatched": bad + abs(len(rows) - len(want))})
        out["byteCheck"] = results

    else:                                                   # claudeCodeCloud
        base = os.path.dirname(q("select lake_path from EV where locator like '%.content[%' limit 1")[0][0])
        load = lambda name: json.load(open(os.path.join(LAKE, base, name)))["claude_code_cloud"]
        items, msgs = load("channel_session_transcripts.json"), load("channels/messages.json")
        out["rawRecords"] = len(items) + len(msgs)
        out["rawUserRecords"] = sum(i["role"] == "user" for i in items) + sum(bool(m["author_account_uuid"]) for m in msgs)
        pool = sorted({i["session_id"] for i in items if i["role"] == "user"
                       and any(b["type"] == "text" for b in i["content"])})
        results = []
        for sid in rng.sample(pool, min(2, len(pool))):
            rows = [r[0] for r in db.execute(f"select text from {src} where session_id = ? and role = 'user' and "
                                             f"kind = 'message' order by seq", [sid]).fetchall()]
            want = [b["text"] for i in items if i["session_id"] == sid and i["role"] == "user"
                    for b in i["content"] if b["type"] == "text"]
            results.append({"session": sid[:13], "userMessages": len(want),
                            "mismatched": sum(a.encode() != b.encode() for a, b in zip(rows, want)) + abs(len(rows) - len(want))})
        rows = [r[0] for r in db.execute(f"select text from {src} where role = 'user' and native_id like 'cmsg_%' "
                                         f"order by seq").fetchall()]
        want = [m["text"] for m in msgs if m["author_account_uuid"]]
        results.append({"session": "channel chat", "userMessages": len(want),
                        "mismatched": sum((a or "").encode() != (b or "").encode() for a, b in zip(rows, want))
                        + abs(len(rows) - len(want))})
        out["byteCheck"] = results
    return out


def main():
    db = duckdb.connect()
    db.execute("set timezone = 'UTC'")
    report = {p: check(db, p) for p in PRODUCTS if glob.glob(f"{EVENTS_DIR}/product={p}/*.parquet")}
    os.makedirs(REPORTS, exist_ok=True)
    with open(os.path.join(REPORTS, "claudeCodeChecks.json"), "w", encoding="utf-8") as fh:
        json.dump(report, fh, indent=1)
    print(json.dumps(report, indent=1))
    failed = [p for p, r in report.items() if r["duplicateEventIds"] or r["sessionsWithoutOneSeq0"]
              or r["sessionsWithSeqGaps"] or r.get("rawRecordsWithoutEvent") or any(b["mismatched"] for b in r["byteCheck"])]
    if failed:
        sys.exit(f"checks failed for: {failed}")


if __name__ == "__main__":
    main()
