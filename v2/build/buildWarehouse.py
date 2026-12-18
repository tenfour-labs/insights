"""Build the warehouse database from the events Parquet files.

Run:  cd v2 && .venv/bin/python build/buildWarehouse.py

Version 2 (2026-11-10), reworked after an independent review. Steps:
  1. Load every events Parquet file into one DuckDB table `events`.
  2. Pick the candidates: every event that could carry something Darrell wrote, said, or
     decided. That is user-side messages, plus queued prompts, dialog answers stored as
     tool output, permission answers, undo records, interrupts, and feedback.
  3. Judge each candidate with build/humanRules.py -> table `human_decisions`
     (author, signal, rule, cleaned text).
  4. Mark copies in `copy_of` (a second log entry, a replay in a resumed or forked
     session, an import, a history-file line whose session survives). A copy keeps its
     author; it is never counted twice.
  5. Build `human_messages`: each row Darrell wrote or might have written, with the
     model's messages before and after it attached by position in the session.
  6. Flag credentials and personal data, build `sessions`, a search index, and Parquet copies.

Everything here can be rebuilt from the lake, so the database is safe to delete.
"""
import glob, json, os, sys, time
from pathlib import Path

import duckdb
import pyarrow as pa

sys.path.insert(0, os.path.dirname(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "lake"))
import humanRules
import extractExecutionSignals
import tombstones

HOME = os.path.expanduser("~")
WH = os.path.expanduser(os.environ.get("TF_WAREHOUSE_DIR") or os.path.join(HOME, "data/aiCorpus/warehouse"))
DB = os.path.expanduser(os.environ.get("TF_WAREHOUSE_DB") or os.path.join(WH, "corpus.duckdb"))
LAKE = Path(os.environ.get("TF_LAKE_DIR") or Path.home() / "data/aiCorpus/lake").expanduser()
TOOL_TEXT_LIMIT = 600   # tool calls and tool results are shortened inside attached context;
                        # their full text stays in `events`
TURN_STARTS = "('prompt', 'queuedPrompt', 'command', 'attachmentOnly')"       # acts that begin a new turn
IN_CONVERSATION = ("('prompt', 'queuedPrompt', 'command', 'attachmentOnly', 'blank', 'dialogAnswer', 'toolRejection', "
                   "'permissionDecision', 'interrupt', 'undo')")
TREE_PRODUCTS = "('chatgpt', 'claudeAi', 'claudeDesign')"                     # conversations stored as a reply tree
AGENT_PRODUCTS = "('claudeCode', 'cowork', 'claudeCodeCloud', 'codex', 'hermes', 'openclaw', 'dsh', 'opencode', 'cursor', 'tokenDashboard', 'gymLedger', 'antigravity', 'geminiCli', 'grokCli')"
RT = "coalesce(json_extract_string({a}.source_flags, '$.record'), json_extract_string({a}.source_flags, '$.record_type'), '')"
PT = "coalesce(json_extract_string({a}.source_flags, '$.payload'), json_extract_string({a}.source_flags, '$.payload_type'), '')"
QUEUED = ("((json_extract_string({a}.source_flags, '$.type') = 'queue-operation' and json_extract_string({a}.source_flags, '$.operation') = 'enqueue')"
          " or json_extract_string({a}.source_flags, '$.attachment.type') = 'queued_command')")
# Logs of typed prompts kept apart from the session logs: (which events, which products' sessions
# could hold the same prompt, whether timestamps can be compared).
CURSOR_HISTORY = "(e.product = 'cursor' and json_extract_string(e.source_flags, '$.store') in ('aiService.prompts', 'aiService.generations'))"
GROK_HISTORY = "(e.product = 'grokCli' and json_extract_string(e.source_flags, '$.file') = 'prompt_history.jsonl')"
HISTORY_FAMILIES = (("e.product = 'claudeCodeHistory'", "('claudeCode', 'cowork', 'claudeCodeCloud', 'tokenDashboard', 'gymLedger')", True),
                    ("e.product = 'codexHistory'", "('codex', 'hermes')", True),
                    ("e.product = 'codexDictation'", "('codex', 'hermes')", True),
                    ("e.product = 'opencodeHistory'", "('opencode', 'augustDb')", False),
                    ("e.product = 'omnigentHistory'", "('none')", False),
                    (CURSOR_HISTORY, "('cursor')", False),
                    (GROK_HISTORY, "('grokCli')", False))
SECRET_PATTERNS = {
    "anthropicKey": r"\bsk-ant-[A-Za-z0-9_-]{20,}",
    "openaiKey": r"\bsk-(proj-|svcacct-|admin-)?[A-Za-z0-9_-]{40,}",
    "githubToken": r"(ghp|gho|ghs|ghu)_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{40,}",
    "awsAccessKey": r"\bAKIA[0-9A-Z]{16}\b",
    "slackToken": r"xox[abprs]-[A-Za-z0-9-]{20,}",
    "googleApiKey": r"AIza[0-9A-Za-z_-]{35}",
    "huggingFaceToken": r"\bhf_[A-Za-z0-9]{30,}",
    "privateKeyBlock": r"-----BEGIN [A-Z ]*PRIVATE KEY-----",
}
PII_PATTERNS = {
    "email": r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}",
    "phoneLike": r"(\+?1[ .-]?)?\(?\d{3}\)?[ .-]\d{3}[ .-]\d{4}\b",
    "cardLike": r"\b(?:\d[ -]?){13,16}\b",
    "passwordPhrase": r"(?i)\bpassword (is|was)\b|\bpassword:\s*\S",
    "ssnLike": r"\b\d{3}-\d{2}-\d{4}\b",
}


def _duckdb_memory_limit():
    override = os.environ.get("TF_DUCKDB_MEMORY_LIMIT", "").strip()
    if override:
        return override
    try:
        pages = os.sysconf("SC_PHYS_PAGES")
        page_size = os.sysconf("SC_PAGE_SIZE")
    except (AttributeError, ValueError, OSError):
        return "8GB"
    if pages <= 0 or page_size <= 0:
        return "8GB"
    half_gib = pages * page_size // (2 * 1024**3)
    return f"{max(4, min(64, half_gib))}GB"


def main():
    t0 = time.time()
    busy = glob.glob(os.path.join(WH, "events", "*", ".writing-*"))
    if busy:
        sys.exit("A reader is still writing (or crashed mid-run), so the events are incomplete:\n  "
                 + "\n  ".join(busy) + "\nWait for it to finish, or rerun that reader, then build again.")
    partitions = glob.glob(os.path.join(glob.escape(WH), "events", "*", "*.parquet"))
    if not partitions:
        sys.exit("No event Parquet files found. Run bash v2/bin/dailyCapture.sh, then run bin/refreshWarehouse.py from v2.")
    Path(DB).parent.mkdir(parents=True, exist_ok=True)
    tmp = DB + ".building"
    for p in (tmp, tmp + ".wal"):
        if os.path.exists(p):
            os.remove(p)
    os.makedirs(os.path.join(WH, "tmp"), exist_ok=True)
    con = duckdb.connect(tmp)
    con.execute("set preserve_insertion_order=false")
    con.execute("set memory_limit = ?", [_duckdb_memory_limit()])
    con.execute("set temp_directory = ?", [os.path.join(WH, "tmp")])

    def one(sql):
        return con.execute(sql).fetchall()[0][0]

    def step(label):
        print(f"  {label}  ({time.time()-t0:.0f}s)", flush=True)

    # ---- 1. events ----
    con.execute("""
        create table events as
        select * from read_parquet(?, hive_partitioning=false, union_by_name=true)
        order by product, session_id, seq""", [sorted(partitions)])
    tomb_res = tombstones.apply_tombstones_to_duckdb(con, manifest_dir=LAKE / "manifest", sync_first=True)
    if tomb_res["tombstoneCount"] > 0 or tomb_res["removedRows"] > 0:
        print(
            f"tombstones: {tomb_res['tombstoneCount']} active exclusions, "
            f"removed {tomb_res['removedRows']:,} rows",
            flush=True,
        )
    print(f"events: {one('select count(*) from events'):,} rows, "
          f"{one('select count(*) - count(distinct event_id) from events')} duplicate ids", flush=True)

    # ---- 2. facts the rules need that only the whole session shows ----
    # Codex (and Hermes on Codex) log a typed prompt twice: as sent to the model, and as a screen event.
    con.execute(f"""
        create temp table ui_copies as
        select ev.event_id from events ev
        where ev.product in ('codex', 'hermes') and ev.role = 'user' and ev.kind = 'message'
          and {RT.format(a='ev')} = 'event_msg' and {PT.format(a='ev')} in ('user_message', 'item_completed')
          and exists (select 1 from events ri
                      where ri.product = ev.product and ri.session_id = ev.session_id and ri.role = 'user'
                        and ri.kind = 'message' and {RT.format(a='ri')} = 'response_item'
                        and contains(ri.text, trim(ev.text)))""")
    # In a Codex child thread, text Darrell typed into the app carries the app's client id on its
    # screen event. The model-facing copy of the same text has no such mark, so find it by its text.
    con.execute(f"""
        create temp table typed_twins as
        select distinct ri.event_id from events ri join events ev
          on ev.product = ri.product and ev.session_id = ri.session_id
        where ri.product = 'codex' and ri.is_subagent and ri.role = 'user' and ri.kind = 'message'
          and {RT.format(a='ri')} = 'response_item'
          and ev.role = 'user' and ev.kind = 'message' and json_extract_string(ev.source_flags, '$.client_id') is not null
          and length(trim(ev.text)) > 0 and contains(ri.text, trim(ev.text))""")
    con.execute("""
        create temp table later_bubbles as
        select event_id from (
            select event_id, row_number() over (partition by session_id order by seq) rn
            from events where product = 'cursor' and role = 'user' and kind = 'message'
              and coalesce(json_extract_string(source_flags, '$.store'), 'bubble') = 'bubble') where rn > 1""")
    signal_re = humanRules.TOOL_RESULT_SIGNAL_SQL.replace("'", "''")

    # ---- 3. candidates and verdicts ----
    # Two bulk cases are settled in SQL so their text never leaves the database.
    con.execute(f"""
        create table human_decisions as
        select event_id, 'notDarrell' as author, 'none' as signal, 'text' as modality, 'direct' as via,
               case when kind = 'tool_result' then 'row.toolResult' else 'row.subagentSession' end as rule,
               null::varchar as copy_of, null::varchar as text_typed, null::varchar as pasted_text,
               null::varchar as removed_spans
        from events
        where role = 'user' and kind <> 'meta'
          and ((kind = 'tool_result' and not regexp_matches(coalesce(text, ''), '{signal_re}'))
               or (is_subagent and kind <> 'tool_result' and product not in ('codex', 'cursor')))""")
    session_meta = {}
    for product, sid, cj in con.execute("""select product, session_id, content_json from events
                                           where seq = 0 and kind = 'meta' and product = 'codex'""").fetchall():
        try:
            session_meta[(product, sid)] = json.loads(cj) if cj else {}
        except ValueError:
            session_meta[(product, sid)] = {}
    # The usage dashboard recorded how each Claude Code session was started. The July database
    # did not, so its rows borrow that fact from the dashboard row of the same session.
    for sid, entry in con.execute("""select session_id, any_value(json_extract_string(source_flags, '$.entrypoint'))
                                     from events where product = 'tokenDashboard' group by 1""").fetchall():
        session_meta[("gymLedger", sid)] = {"entrypoint": entry}
    history_list = ", ".join(f"'{p}'" for p in humanRules.HISTORY_PRODUCTS + ("codexDictation",))
    cur = con.execute(f"""
        select e.event_id, e.product, e.session_id, e.client, e.role, e.kind, e.text, e.source_flags, e.is_subagent,
               e.attachments, (tt.event_id is not null) as typed_twin, (uc.event_id is not null) as ui_copy,
               (lb.event_id is not null) as later_in_chat
        from events e
        left join typed_twins tt using (event_id) left join ui_copies uc using (event_id)
        left join later_bubbles lb using (event_id)
        where e.event_id not in (select event_id from human_decisions)
          and ((e.role = 'user' and e.kind <> 'meta')
               or e.kind in ('feedback', 'interrupt')
               or (e.product in ({history_list}) and e.kind <> 'meta')
               or {CURSOR_HISTORY} or {GROK_HISTORY}
               or (e.product in ('claudeCode', 'cowork') and {QUEUED.format(a='e')})
               or (e.kind = 'tool_result' and e.role <> 'user' and regexp_matches(coalesce(e.text, ''), '^\\s*\\{{"answers"|"ev":"answered"'))
               or (e.product = 'cowork' and json_extract_string(e.source_flags, '$.subtype') = 'permission_response')
               or (e.product = 'codex' and {PT.format(a='e')} = 'thread_rolled_back'))""")
    names = [c[0] for c in cur.description]
    rows = []
    while True:
        chunk = cur.fetchmany(20000)
        if not chunk:
            break
        for r in chunk:
            r = dict(zip(names, r))
            r["session"] = session_meta.get((r["product"], r["session_id"].split(":")[0] if r["product"] == "gymLedger"
                                             else r["session_id"]))
            d = humanRules.decide(r)
            flags = humanRules.flags_of(r)
            copy_of = ("secondLogCopy" if r["ui_copy"] or (r["product"] == "cursor" and flags.get("store") == "agentKv")
                       else "replay" if flags.get("replayed") else None)
            keep = d["author"] != "notDarrell"
            rows.append({"event_id": r["event_id"], "author": d["author"], "signal": d["signal"],
                         "modality": d["modality"], "via": d["via"], "rule": d["rule"], "copy_of": copy_of,
                         "text_typed": d["text_typed"] if keep else None, "pasted_text": d["pasted"] if keep else None,
                         "removed_spans": json.dumps(d["removed"]) if d["removed"] else None})
    schema = pa.schema([(n, pa.large_string() if n in ("text_typed", "pasted_text") else pa.string()) for n in
                        ("event_id", "author", "signal", "modality", "via", "rule", "copy_of", "text_typed",
                         "pasted_text", "removed_spans")])
    con.register("decisions_arrow", pa.Table.from_pylist(rows, schema=schema))
    con.execute("insert into human_decisions select * from decisions_arrow")
    print(f"human_decisions: {one('select count(*) from human_decisions'):,} rows ({len(rows):,} judged by the rule file)", flush=True)

    # ---- 4. batches and copies ----
    # One opening text that starts many sessions of an agent tool on the same day.
    con.execute(f"""
        create temp table batch_firsts as
        with firsts as (
            select d.event_id, e.product, e.ts_utc::date as day,
                   left(regexp_replace(d.text_typed, '\\s+', ' ', 'g'), 80) as head,
                   row_number() over (partition by e.product, e.session_id order by e.seq) as rn
            from human_decisions d join events e using (event_id)
            where d.author in ('darrell', 'unsure') and d.signal = 'prompt' and d.copy_of is null and e.product in {AGENT_PRODUCTS}),
        grp as (select product, head, day, count(*) as sessions from firsts where rn = 1 and length(head) >= 40
                group by all having count(*) >= 5)
        select f.event_id, g.sessions from firsts f join grp g using (product, head, day) where f.rn = 1""")
    con.execute("""update human_decisions d set author = case when b.sessions >= 20 then 'notDarrell' else 'unsure' end,
                       rule = case when b.sessions >= 20 then 'row.fanOutBatch'
                                   when d.author = 'darrell' then 'row.sameOpeningInManySessions' else d.rule end,
                       signal = case when b.sessions >= 20 then 'none' else d.signal end
                   from batch_firsts b where d.event_id = b.event_id""")

    # Three stores can hold the same Claude Code record: the session log, the July database, and
    # the usage dashboard. The session log is counted first, then the July database (it has the
    # model's replies), then the dashboard.
    con.execute("""
        update human_decisions d set copy_of = 'secondLogCopy'
        from events e
        where d.event_id = e.event_id and e.product in ('tokenDashboard', 'gymLedger') and d.copy_of is null
          and split_part(e.session_id, ':', 1) in (select distinct session_id from events
                                                   where product in ('claudeCode', 'cowork', 'claudeCodeCloud'))""")
    con.execute("""
        update human_decisions d set copy_of = 'secondLogCopy'
        from events e
        where d.event_id = e.event_id and e.product = 'tokenDashboard' and d.copy_of is null
          and exists (select 1 from events m
                      where m.product = 'gymLedger' and m.session_id = e.session_id and m.role = 'user'
                        and m.kind = 'message'
                        and (trim(m.text) = trim(e.text)
                             or (length(trim(e.text)) >= 60 and contains(m.text, left(trim(e.text), 60)))))""")
    # Dashboard and July-database rows carry no flag for inserted records. An opening of 40 or more
    # characters that opens rows in 3 or more sessions is an expanded command body, a scripted
    # prompt, or a pasted template.
    con.execute("""
        update human_decisions d set author = 'unsure', rule = x.new_rule
        from (select event_id, new_rule from (
                select d.event_id, d.author,
                       case when e.product = 'tokenDashboard' then 'dashboard' else 'julyDb' end
                           || '.sameOpeningInSeveralSessions' as new_rule,
                       left(regexp_replace(d.text_typed, '\\s+', ' ', 'g'), 80) as head,
                       count(distinct split_part(e.session_id, ':', 1)) over (
                           partition by left(regexp_replace(d.text_typed, '\\s+', ' ', 'g'), 80)) as sessions
                from human_decisions d join events e using (event_id)
                where e.product in ('tokenDashboard', 'gymLedger') and d.author in ('darrell', 'unsure')
                  and d.signal = 'prompt' and d.copy_of is null)
              where sessions >= 3 and length(head) >= 40 and author = 'darrell') x
        where d.event_id = x.event_id""")

    # A history-file line (or dictation log line) is a copy when a session still holds the same text.
    for hist, family, timed in HISTORY_FAMILIES:
        window = "and m.ts_utc between e.ts_utc - interval 10 minute and e.ts_utc + interval 10 minute" if timed else ""
        con.execute(f"""
            update human_decisions d set copy_of = 'history'
            from events e
            where d.event_id = e.event_id and {hist} and length(trim(coalesce(e.text, ''))) > 0
              and exists (
                  select 1 from events m
                  where m.product in {family} and m.event_id <> e.event_id
                    and ((m.role = 'user' and m.kind = 'message') or {QUEUED.format(a='m')})
                    {window}
                    and contains(m.text, left(trim(e.text), 60)))""")
        con.execute(f"""
            update human_decisions d set signal = 'promptOnlyInHistory'
            from events e where d.event_id = e.event_id and {hist} and d.copy_of is null
              and length(trim(coalesce(e.text, ''))) > 0""")
        con.execute(f"""
            update human_decisions d set signal = 'blank'
            from events e where d.event_id = e.event_id and {hist} and d.copy_of is null
              and length(trim(coalesce(e.text, ''))) = 0""")
    # August-database prompts count only when no raw log of their session is in the lake.
    con.execute("""
        update human_decisions d set copy_of = 'augustDb', signal = 'augustDbCopy'
        from events e
        where d.event_id = e.event_id and e.product = 'augustDb'
          and substr(e.session_id, instr(e.session_id, ':') + 1) in
              (select distinct session_id from events where product <> 'augustDb')""")
    # Turns the Codex app imported from another tool are copies when that tool's own log holds the text.
    con.execute("""
        update human_decisions d set copy_of = 'import'
        from events e
        where d.event_id = e.event_id and e.product = 'codex' and d.copy_of is null and d.author <> 'notDarrell'
          and coalesce(json_extract_string(e.source_flags, '$.imported_turn'),
                       json_extract_string(e.source_flags, '$.imported_from')) is not null
          and md5(trim(coalesce(d.text_typed, ''))) in (
              select md5(trim(coalesce(d2.text_typed, ''))) from human_decisions d2 join events e2 using (event_id)
              where e2.product not in ('codex', 'codexHistory', 'codexDictation', 'augustDb') and d2.author <> 'notDarrell')""")
    # A queued prompt is logged when typed and again when delivered. Keep the delivered message.
    con.execute(f"""
        update human_decisions d set copy_of = 'secondLogCopy'
        from events e
        where d.event_id = e.event_id and d.copy_of is null and d.author <> 'notDarrell'
          and {QUEUED.format(a='e')} and length(trim(coalesce(e.text, ''))) > 0
          and exists (
              select 1 from events m
              where m.product = e.product and m.session_id = e.session_id and m.event_id <> e.event_id
                and ((m.role = 'user' and m.kind = 'message' and contains(m.text, trim(e.text)))
                     or (json_extract_string(e.source_flags, '$.type') = 'queue-operation'
                         and json_extract_string(m.source_flags, '$.attachment.type') = 'queued_command'
                         and trim(m.text) = trim(e.text))))""")
    # Codex writes two records for one stop.
    con.execute("""
        update human_decisions d set copy_of = 'secondLogCopy'
        from events e
        where d.event_id = e.event_id and d.rule = 'codex.turnAborted'
          and exists (select 1 from events m join human_decisions dm using (event_id)
                      where m.product = e.product and m.session_id = e.session_id and dm.rule = 'row.interrupt'
                        and abs(m.seq - e.seq) <= 3)""")
    # Codex realtime speech sits in the session log and again in the app's thread database.
    con.execute("""
        update human_decisions d set copy_of = 'secondLogCopy'
        from events e
        where d.event_id = e.event_id and d.rule = 'codex.realtimeTranscript' and length(trim(coalesce(d.text_typed, ''))) > 0
          and exists (select 1 from events m join human_decisions dm using (event_id)
                      where m.product = e.product and m.session_id = e.session_id and dm.rule = 'codex.realtimeVoice'
                        and (contains(dm.text_typed, trim(d.text_typed)) or contains(d.text_typed, trim(dm.text_typed))))""")
    # The OpenClaw voice client passes each utterance on to a coding agent, so the same words show up
    # in two products within two minutes. Only that pairing is a copy. The same prompt sent by hand
    # to two different models (ChatGPT and claude.ai, for example) is two real sends and counts twice.
    con.execute("""
        update human_decisions d set copy_of = 'crossProduct'
        from (select event_id from (
                select d.event_id, e.product, e.ts_utc,
                       lag(e.product) over w as prev_product, lag(e.ts_utc) over w as prev_ts
                from human_decisions d join events e using (event_id)
                where d.author <> 'notDarrell' and d.copy_of is null and d.signal in ('prompt', 'queuedPrompt')
                  and length(trim(coalesce(d.text_typed, ''))) >= 20 and e.ts_utc is not null
                window w as (partition by md5(trim(d.text_typed)) order by e.ts_utc, e.product))
              where prev_product is not null and prev_product <> product and ts_utc - prev_ts <= interval 2 minute
                and 'openclaw' in (product, prev_product)) x
        where d.event_id = x.event_id""")
    # A line of a hand-saved transcript that an account export also holds, word for word.
    con.execute("""
        update human_decisions d set copy_of = 'crossProduct'
        from events e
        where d.event_id = e.event_id and e.product = 'savedTranscript' and d.copy_of is null
          and d.author <> 'notDarrell' and length(trim(coalesce(d.text_typed, ''))) >= 20
          and exists (select 1 from human_decisions d2 join events e2 using (event_id)
                      where e2.product in ('chatgpt', 'claudeAi') and d2.author <> 'notDarrell'
                        and d2.copy_of is null and trim(d2.text_typed) = trim(d.text_typed))""")
    # A dashboard prompt that no session log holds: the text survives with no model text around it.
    con.execute("""
        update human_decisions d set signal = 'promptOnlyInDashboard'
        from events e where d.event_id = e.event_id and e.product = 'tokenDashboard'
          and d.signal = 'prompt' and d.copy_of is null and d.author <> 'notDarrell'""")
    step("copies marked")

    # ---- 5. human_messages with context attached by position ----
    con.execute(f"""
        create temp table codex_ri_sessions as
        select distinct product, session_id from events e
        where product in ('codex', 'hermes') and role = 'assistant' and kind = 'message' and {RT.format(a='e')} = 'response_item'""")
    con.execute(f"""
        create temp table flow as
        select e.product, e.session_id, e.seq, e.event_id, e.role, e.kind, e.model,
               (e.role = 'assistant' and e.kind = 'message' and length(trim(coalesce(e.text, ''))) > 0) as is_am,
               (d.author in ('darrell', 'unsure') and d.signal in {TURN_STARTS} and d.copy_of is null) is true as is_start
        from events e left join human_decisions d using (event_id)
        left join codex_ri_sessions crs on crs.product = e.product and crs.session_id = e.session_id
        where (coalesce(e.on_main_path, true) or e.product not in {TREE_PRODUCTS})
          and not (crs.session_id is not null and e.role = 'assistant' and {RT.format(a='e')} = 'event_msg')
          and not (d.copy_of is not null and d.copy_of in ('secondLogCopy', 'replay') and e.role in ('user', 'meta'))""")
    con.execute("""
        create temp table flow2 as
        select *,
               sum(is_start::int) over w_all as turn,
               max(case when is_am then seq end) over w_before as prev_am_seq,
               min(case when is_am then seq end) over w_after as next_am_seq
        from flow
        window w_all as (partition by product, session_id order by seq rows between unbounded preceding and current row),
               w_before as (partition by product, session_id order by seq rows between unbounded preceding and 1 preceding),
               w_after as (partition by product, session_id order by seq rows between 1 following and unbounded following)""")
    con.execute(f"""
        create temp table turn_ctx as
        select t.product, t.session_id, t.turn,
               list({{'seq': e.seq, 'role': e.role, 'kind': e.kind, 'model': e.model, 'chars': length(e.text),
                      'text': case when e.kind in ('tool_call', 'tool_result', 'meta', 'system_prompt', 'context_injection')
                                   then left(e.text, {TOOL_TEXT_LIMIT}) else e.text end}} order by e.seq)
                   filter (where not t.is_start and e.kind <> 'meta') as items,
               max(e.seq) filter (where t.is_am) as last_am_seq,
               arg_max(e.model, e.seq) filter (where e.role = 'assistant' and e.model is not null) as model,
               count(*) filter (where e.kind = 'tool_call') as tool_calls,
               count(*) filter (where t.is_am) as assistant_messages,
               min(e.seq) filter (where not t.is_start) as seq_from, max(e.seq) filter (where not t.is_start) as seq_to
        from flow2 t join events e using (event_id)
        group by all""")
    step("turn context built")
    con.execute(f"""
        create table human_messages as
        with base as (
            select e.event_id as human_id, e.product, e.client, e.account, e.host, e.session_id, e.session_title,
                   e.seq, e.ts_utc, coalesce(e.on_main_path, true) as on_main_path,
                   d.author, d.signal, d.modality, d.via, d.rule, d.copy_of,
                   e.text as text_raw, d.text_typed, d.pasted_text, d.removed_spans,
                   e.attachments, e.source_flags, e.cwd, e.git_branch, e.lake_path, e.locator,
                   f.turn, f.is_start, f.prev_am_seq, f.next_am_seq
            from human_decisions d join events e using (event_id)
            left join flow2 f using (event_id)
            where d.author <> 'notDarrell')
        select b.* exclude (turn, is_start, prev_am_seq, next_am_seq),
               b.turn as turn_index,
               pa.text as prev_assistant_text,
               na.text as next_assistant_text,
               fa.text as reply_final_text,
               prevt.model as model_before, cur.model as model_after,
               coalesce(cur.tool_calls, 0) as tool_calls_after,
               coalesce(cur.assistant_messages, 0) as assistant_messages_after,
               case when b.is_start then prevt.items else list_filter(cur.items, lambda x: x.seq < b.seq) end as context_before,
               case when b.is_start then cur.items else list_filter(cur.items, lambda x: x.seq > b.seq) end as context_after,
               case when b.is_start then prevt.seq_from else cur.seq_from end as before_seq_from,
               case when b.is_start then prevt.seq_to else b.seq - 1 end as before_seq_to,
               case when b.is_start then cur.seq_from else b.seq + 1 end as after_seq_from,
               cur.seq_to as after_seq_to,
               length(b.text_typed) as chars,
               (b.copy_of is null
                and row_number() over (partition by b.product, md5(coalesce(b.text_raw, '')), b.ts_utc, b.copy_of is null
                                       order by b.session_id, b.seq) = 1) as is_canonical
        from base b
        left join turn_ctx cur on b.signal in {IN_CONVERSATION} and cur.product = b.product
                               and cur.session_id = b.session_id and cur.turn = b.turn
        left join turn_ctx prevt on b.signal in {IN_CONVERSATION} and prevt.product = b.product
                                 and prevt.session_id = b.session_id and prevt.turn = b.turn - 1
        left join events pa on b.signal in {IN_CONVERSATION} and pa.product = b.product
                            and pa.session_id = b.session_id and pa.seq = b.prev_am_seq
        left join events na on b.signal in {IN_CONVERSATION} and na.product = b.product
                            and na.session_id = b.session_id and na.seq = b.next_am_seq
        left join events fa on fa.product = b.product and fa.session_id = b.session_id
                            and fa.seq = cur.last_am_seq and cur.last_am_seq > b.seq
        order by b.ts_utc, b.product, b.session_id, b.seq""")
    # Standing instructions repeat in every conversation: keep the first copy of each distinct text.
    con.execute("""
        update human_messages h set is_canonical = false, copy_of = coalesce(h.copy_of, 'repeatedInstruction')
        from (select human_id, row_number() over (partition by product, md5(coalesce(text_raw, '')) order by ts_utc, human_id) rn
              from human_messages where signal = 'standingInstruction') s
        where h.human_id = s.human_id and s.rn > 1""")

    # Messages on an abandoned branch of a reply tree (Darrell edited the prompt or regenerated the
    # answer) sit outside the main path. Find their neighbours by walking the tree. They get the
    # three neighbour texts and no context lists.
    off = con.execute(f"""select h.human_id, h.product, h.session_id, e.native_id
                          from human_messages h join events e on e.event_id = h.human_id
                          where not h.on_main_path and h.product in {TREE_PRODUCTS}
                            and h.signal in ('prompt', 'attachmentOnly', 'blank')""").fetchall()
    by_session = {}
    for hid, product, sid, nid in off:
        by_session.setdefault((product, sid), []).append((hid, nid))
    fixed = 0
    for (product, sid), items in by_session.items():
        evs = con.execute("""select native_id, parent_native_id, role, kind, text from events
                             where product = ? and session_id = ? order by seq""", [product, sid]).fetchall()
        node = {n: (par, role, kind, text) for n, par, role, kind, text in evs if n}
        kids = {}
        for n, par, role, kind, text in evs:
            if n and par:
                kids.setdefault(par, []).append(n)
        for hid, nid in items:
            prev, curn, hops = None, node.get(nid, (None,))[0], 0
            while curn in node and hops < 50:
                par, role, kind, text = node[curn]
                if role == "assistant" and kind == "message" and text:
                    prev = text; break
                curn, hops = par, hops + 1
            first = last = None
            curn, hops = (kids.get(nid) or [None])[0], 0
            while curn in node and hops < 500:
                par, role, kind, text = node[curn]
                if role == "user" and kind == "message":
                    break
                if role == "assistant" and kind == "message" and text:
                    first = first or text; last = text
                curn, hops = (kids.get(curn) or [None])[0], hops + 1
            con.execute("""update human_messages set prev_assistant_text = ?, next_assistant_text = ?,
                           reply_final_text = ? where human_id = ?""", [prev, first, last, hid])
            fixed += 1
    step(f"human_messages built; {fixed} abandoned-branch messages given neighbours from the reply tree")

    # Text of long pastes and attached files, kept beside the typed text and never merged into it.
    con.execute("alter table human_messages add column attached_text varchar")
    con.execute("""
        update human_messages set attached_text = nullif(array_to_string(list_filter(list_transform(
            from_json(attachments, '["json"]'), lambda x: json_extract_string(x, '$.extracted_content')),
            lambda x: x is not null and x <> ''), chr(10) || '-----' || chr(10)), '')
        where attachments like '%extracted_content%'""")
    con.execute("""update human_messages set attached_text = case when attached_text is null then pasted_text
                       else attached_text || chr(10) || '-----' || chr(10) || pasted_text end
                   where pasted_text is not null""")

    # ---- 6. credentials, personal data, sessions, search ----
    selects = " union all ".join(
        f"select event_id, '{name}' as secret_kind from events where regexp_matches(text, '{pat}')"
        for name, pat in SECRET_PATTERNS.items())
    con.execute(f"create table secret_flags as {selects}")
    con.execute("alter table human_messages add column has_secret boolean default false")
    con.execute("alter table human_messages add column context_has_secret boolean default false")
    con.execute("alter table human_messages add column pii_kinds varchar[]")
    con.execute("update human_messages set has_secret = true where human_id in (select event_id from secret_flags)")
    con.execute("""
        create temp table secret_seqs as
        select distinct e.product, e.session_id, e.seq from secret_flags s join events e using (event_id)""")
    con.execute("""
        update human_messages h set context_has_secret = true
        where exists (select 1 from secret_seqs s
                      where s.product = h.product and s.session_id = h.session_id
                        and s.seq between coalesce(h.before_seq_from, h.seq) and coalesce(h.after_seq_to, h.seq))""")
    pii_expr = "list_filter([" + ", ".join(
        f"case when regexp_matches(text_typed, '{pat}') then '{name}' end" for name, pat in PII_PATTERNS.items()
    ) + "], lambda x: x is not null)"
    con.execute(f"update human_messages set pii_kinds = {pii_expr} where text_typed is not null")
    con.execute("update human_messages set pii_kinds = null where len(pii_kinds) = 0")
    print(f"secret_flags: {one('select count(*) from secret_flags'):,} flagged events; "
          f"{one('select count(*) from human_messages where has_secret')} rows hold one, "
          f"{one('select count(*) from human_messages where context_has_secret')} have one in their context", flush=True)

    con.execute("""
        create table sessions as
        select e.product, e.session_id, any_value(e.session_title) as title, any_value(e.account) as account,
               any_value(e.host) as host, any_value(e.client) as client, bool_and(coalesce(e.is_subagent, false)) as is_subagent,
               any_value(e.parent_session_id) as parent_session_id, any_value(e.cwd) as cwd,
               min(e.ts_utc) as first_ts, max(e.ts_utc) as last_ts, count(*) as events,
               count(*) filter (where d.author = 'darrell' and d.copy_of is null
                                and d.signal in ('prompt', 'queuedPrompt', 'attachmentOnly')) as darrell_prompts,
               list(distinct e.model) filter (where e.model is not null) as models,
               any_value(e.lake_path) as lake_path
        from events e left join human_decisions d using (event_id)
        group by all order by first_ts""")
    # The inspector calls match_bm25 even when the warehouse has no typed messages.
    try:
        con.execute("install fts; load fts")
        con.execute("pragma create_fts_index('human_messages', 'human_id', 'text_typed', overwrite=1)")
        fts = "built on human_messages.text_typed"
    except duckdb.Error as e:              # exact search remains available
        fts = f"not built: {e}"
    sql_wh = WH.replace("'", "''")
    for table in ("human_messages", "sessions", "human_decisions"):
        con.execute(f"copy {table} to '{sql_wh}/{table}.parquet' (format parquet, compression zstd)")
    sig_counts = extractExecutionSignals.build_all_signal_tables(
        con, lake_raw=str(LAKE / "raw"),
        home=HOME if os.environ.get("TF_WAREHOUSE_LIVE") != "0" else os.devnull,
        out_dir=sql_wh,
    )
    step(
        "execution signals built: "
        + ", ".join(f"{k}={v:,}" for k, v in sig_counts.items())
    )
    print(con.sql("select author, signal, count(*) filter (where is_canonical) counted_once, count(*) rows_with_copies "
                  "from human_messages group by all order by 1, 3 desc").limit(60))
    print("full-text index:", fts)
    con.close()
    os.replace(tmp, DB)
    if os.path.exists(tmp + ".wal"):
        os.remove(tmp + ".wal")
    print(f"wrote {DB}  ({os.path.getsize(DB)/1e9:.2f} GB, {time.time()-t0:.0f}s)")


if __name__ == "__main__":
    main()
