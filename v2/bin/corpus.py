"""Look at the warehouse without writing SQL.

  uv run python bin/corpus.py stats
  uv run python bin/corpus.py search "terminal value discount"      (ranked full-text search of your messages)
  uv run python bin/corpus.py show <human_id>                       (one message with the model text around it)
  uv run python bin/corpus.py around <human_id> [n]                 (the n messages before and after, both speakers; default 4)
  uv run python bin/corpus.py session <product> <session_id>        (a whole conversation, in order)
  uv run python bin/corpus.py sql "select product, count(*) from human_messages group by all"
Add --full to show or session to print long texts without shortening.
Add --json to search or show for compact one-line JSON (for agents: fewer tokens, easy to parse).
Search returns only rows counted as yours, once each. Add --all to include copies and `unsure` rows.
"""
import json, os, sys, textwrap

import duckdb

DB = os.path.expanduser("~/data/aiCorpus/warehouse/corpus.duckdb")
FULL = "--full" in sys.argv
JSON = "--json" in sys.argv
ALL = "--all" in sys.argv
ARGS = [a for a in sys.argv[1:] if a not in ("--full", "--json", "--all")]
MESSAGES = "('prompt', 'queuedPrompt', 'attachmentOnly', 'promptOnlyInHistory', 'promptOnlyInDashboard', 'promptOnlyInAugustDb')"


def clip(text, n=1200):
    if text is None:
        return "(none)"
    return text if FULL or len(text) <= n else text[:n] + f"\n... [{len(text) - n:,} more characters; add --full]"


def block(title, text):
    print(f"\n--- {title} " + "-" * max(3, 70 - len(title)))
    print(clip(text))


def around_messages(con, product, sid, seq, n=4, counted_only=True):
    """The n messages before and the n after one position in a conversation, from both speakers.
    Returns (before, here, after). Each item is (seq, role, ts_utc, text, event_id); `here` is empty
    when the event at `seq` is not a counted message.
    counted_only=True keeps a user-side message only where the rules judged it `darrell` or `unsure`.
    build/drawLabelSample.py passes False: a labeler must see each user-side message, whatever the
    rules decided, or the window would carry the verdicts the labels are meant to test."""
    # Codex writes each model message to two log streams. Keep one of them.
    two_streams = con.execute("""select count(*) > 0 from events where product = ? and session_id = ? and role = 'assistant'
                                 and kind = 'message' and json_extract_string(source_flags, '$.record') = 'response_item'""",
                              [product, sid]).fetchall()[0][0]
    one_stream = "and coalesce(json_extract_string(e.source_flags, '$.record'), '') <> 'event_msg'" if two_streams else ""
    kept = "and d.author in ('darrell', 'unsure')" if counted_only else ""
    base = f"""select e.seq, e.role, e.ts_utc, coalesce(d.text_typed, e.text) as text, e.event_id
               from events e left join human_decisions d using (event_id)
               where e.product = ? and e.session_id = ? and e.kind = 'message' and coalesce(e.on_main_path, true)
                 and length(trim(coalesce(d.text_typed, e.text, ''))) > 0
                 and ((e.role = 'assistant' {one_stream})
                      or (e.role = 'user' and d.copy_of is null {kept}))"""
    before = con.execute(base + " and e.seq < ? order by e.seq desc limit ?", [product, sid, seq, n]).fetchall()[::-1]
    here = con.execute(base + " and e.seq = ?", [product, sid, seq]).fetchall()
    after = con.execute(base + " and e.seq > ? order by e.seq limit ?", [product, sid, seq, n]).fetchall()
    return before, here, after


def main():
    if not ARGS:
        sys.exit(__doc__)
    con = duckdb.connect(DB, read_only=True)
    cmd = ARGS[0]
    if cmd == "stats":
        print(con.sql(f"""select product, min(ts_utc)::date as first_day, max(ts_utc)::date as last_day,
                         count(*) filter (where signal in {MESSAGES}) as your_messages,
                         count(*) filter (where signal not in {MESSAGES} and signal not in ('standingInstruction', 'blank')) as your_decisions,
                         count(distinct session_id) as conversations
                         from human_messages where author = 'darrell' and is_canonical
                         group by all order by first_day""").limit(60))
        print(con.sql(f"""select coalesce(year(ts_utc)::varchar, 'no date') as year, count(*) as your_messages,
                         sum(chars)::bigint as characters, count(*) filter (where modality = 'voice') as spoken
                         from human_messages where author = 'darrell' and is_canonical and signal in {MESSAGES}
                         group by all order by 1"""))
        print(con.sql("""select signal, count(*) as counted_once from human_messages
                         where author = 'darrell' and is_canonical group by all order by 2 desc"""))
    elif cmd == "search":
        q = " ".join(ARGS[1:])
        rows = con.execute("""
            select human_id, ts_utc::date, product, left(replace(text_typed, chr(10), ' '), 110), score
            from (select *, fts_main_human_messages.match_bm25(human_id, ?, fields := 'text_typed') as score
                  from human_messages""" + ("" if ALL else " where is_canonical and author = 'darrell'") + """)
            where score is not null order by score desc limit 20""", [q]).fetchall()
        if JSON:
            for hid, day, product, text, score in rows:
                print(json.dumps({"id": hid, "day": str(day), "product": product, "text": text}, ensure_ascii=False))
            return
        for hid, day, product, text, score in rows:
            print(f"{hid}  {day}  {product:<11} {text}")
        print(f"\n{len(rows)} shown. Open one with: corpus.py show <id>")
    elif cmd == "show":
        r = con.execute("""select product, session_id, session_title, ts_utc, turn_index, author, signal, modality,
                           rule, model_before, model_after, tool_calls_after, removed_spans, text_raw, text_typed,
                           prev_assistant_text, next_assistant_text, reply_final_text, lake_path, locator,
                           copy_of, attached_text
                           from human_messages where human_id = ?""", [ARGS[1]]).fetchall()
        if not r:
            d = con.execute("""select d.author, d.rule, e.product, e.role, e.kind, left(e.text, 400) from human_decisions d
                               join events e using (event_id) where event_id = ?""", [ARGS[1]]).fetchall()
            if d:
                print(f"This event is not in human_messages. Verdict: author={d[0][0]}, rule={d[0][1]} "
                      f"({d[0][2]}, {d[0][3]}/{d[0][4]}). First 400 characters:\n{d[0][5]}")
                return
            sys.exit("no such id in human_messages or human_decisions")
        (product, sid, title, ts, turn, author, signal, modality, rule, mb, ma, tools, removed, raw, typed,
         prev, nxt, final, lake, loc, copy_of, attached) = r[0]
        if JSON:
            print(json.dumps({"id": ARGS[1], "product": product, "session": sid, "title": title, "ts": str(ts),
                              "turn": turn, "author": author, "signal": signal, "modality": modality, "rule": rule,
                              "before": prev if FULL else (prev or "")[-1500:], "you": typed,
                              "after": nxt if FULL else (nxt or "")[:1500],
                              "final": None if final == nxt else (final if FULL else (final or "")[:1500])},
                             ensure_ascii=False))
            return
        print(f"{product} | {title or '(untitled)'} | {ts} | message {turn} of the conversation")
        print(f"author={author} signal={signal} modality={modality} decided by rule={rule}"
              + (f" | a copy ({copy_of}), not counted" if copy_of else ""))
        print(f"model before={mb} after={ma} | tool calls before the next message={tools}")
        print(f"raw file: {lake}  at {loc}\nsession: {sid}")
        block("MODEL, just before", prev)
        block("YOU", typed)
        if removed:
            print(f"[machine-inserted text was removed from the above: {removed}]")
        if attached:
            block("PASTED OR ATTACHED TEXT (kept apart from what you typed)", attached)
        block("MODEL, first reply", nxt)
        if final and final != nxt:
            block("MODEL, last reply before your next message", final)
    elif cmd == "session":
        rows = con.execute("""select seq, role, kind, model, ts_utc, text from events
                              where product = ? and session_id = ? order by seq""", ARGS[1:3]).fetchall()
        for seq, role, kind, model, ts, text in rows:
            if kind == "meta":
                continue
            print(f"\n[{seq}] {role}/{kind} {model or ''} {ts or ''}")
            print(textwrap.indent(clip(text, 800), "    "))
    elif cmd == "around":
        # A wider window than `show`: the last n and next n messages of both speakers. Useful in voice
        # conversations, where the model's message just before yours is often a one-word "Mm-hmm."
        n = int(ARGS[2]) if len(ARGS) > 2 else 4
        r = con.execute("select product, session_id, seq, session_title, ts_utc from human_messages where human_id = ?",
                        [ARGS[1]]).fetchall()
        if not r:
            sys.exit("no such id in human_messages")
        product, sid, seq, title, ts = r[0]
        before, here, after = around_messages(con, product, sid, seq, n)
        if JSON:
            print(json.dumps([{"seq": q, "who": "you" if role == "user" else "model", "this": eid_ == ARGS[1],
                               "text": text if FULL else text[:1500]} for q, role, _, text, eid_ in before + here + after],
                             ensure_ascii=False))
            return
        print(f"{product} | {title or '(untitled)'} | {ts}\nsession: {sid}")
        for q, role, _, text, eid_ in before + here + after:
            who = "YOU" if role == "user" else "MODEL"
            block(f"{who}  <== this message" if eid_ == ARGS[1] else who, text)
    elif cmd == "sql":
        cur = con.execute(ARGS[1])
        cols, rows = [d[0] for d in cur.description], cur.fetchall()
        if JSON:
            for r in rows:
                print(json.dumps(dict(zip(cols, r)), ensure_ascii=False, default=str))
        elif any(isinstance(v, str) and len(v) > 60 for r in rows for v in r):
            # A table would cut long text to the terminal width, so print one block per row.
            cap = None if FULL else 1200
            for i, r in enumerate(rows, 1):
                print(f"--- row {i} of {len(rows)} " + "-" * 50)
                for c, v in zip(cols, r):
                    if isinstance(v, str) and len(v) > 60:
                        cut = v if cap is None or len(v) <= cap else v[:cap] + f" ... [{len(v) - cap:,} more characters; add --full]"
                        print(f"{c}:")
                        for para in cut.splitlines():
                            print(textwrap.fill(para, 100, initial_indent="    ", subsequent_indent="    ") if para.strip() else "")
                    else:
                        print(f"{c}: {v}")
        else:
            print(con.sql(ARGS[1]))
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    main()
