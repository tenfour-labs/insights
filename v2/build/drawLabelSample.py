"""Draw the sample of rows that labelers judge by hand.

Run:  uv run python build/drawLabelSample.py                          (200 rows, sample name sample200)
      uv run python build/drawLabelSample.py --rows 10 --name dryRun10

What it does
  1. Takes the candidate events in `human_decisions`, joined to `events` for their text.
  2. Sorts them into 10 groups: one group per doubtful rule, and "other" groups per verdict.
     Statisticians call each group a stratum, and this kind of sample a stratified sample.
  3. Picks a set number of rows from each group. The pick is random and repeatable: within a
     group, rows are ordered by md5(event_id + seed) and the first n are taken.
  4. Writes three files to ~/data/aiCorpus/warehouse/labels/<name>/ (outside git, because two
     of them hold message text):
       rows.jsonl        what a labeler sees: the text, the 4 messages before and after it from
                         both sides of the conversation, product, date. It holds no rule and no
                         verdict. One trace of the rules remains: for a row the rules kept, the text
                         is shown after the rules removed app-inserted blocks.
       answerKey.jsonl   the rule and the verdict for each row. Labelers do not open it.
       sampleInfo.json   the seed, the size of each group in the sample and in the warehouse.

Which events can be picked (the sampling frame)
  - Verdict `darrell` or `unsure`: messages counted once (is_canonical) that have text.
    Decisions (dialog answers, commands, interrupts), standing instructions, and uploaded
    project files are left out: "did you send this message" is the wrong question for them.
  - Verdict `notDarrell`: each original event that has text.
"""
import argparse, hashlib, json, os, sys, time

import duckdb

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "bin"))
from corpus import around_messages          # the query behind `bin/corpus.py around`

WH = os.path.expanduser("~/data/aiCorpus/warehouse")
DB = os.path.join(WH, "corpus.duckdb")
SEED = "labelSeed20261112"
MESSAGES = "('prompt', 'queuedPrompt', 'attachmentOnly', 'promptOnlyInHistory', 'promptOnlyInDashboard', 'promptOnlyInAugustDb')"

# (group, verdict, rows in a 200-row sample). 150 of the 200 go to the six rules that
# docs/rulesToJudge.md or the 2026-11-10 review marks as doubtful.
PLAN = [
    ("claude.userMessage", "darrell", 30),
    ("codex.userMessage", "darrell", 25),
    ("dashboard.userMessage", "darrell", 25),
    ("julyDb.userMessage", "darrell", 25),
    ("otherDarrellRules", "darrell", 20),
    ("claude.headlessSession", "unsure", 25),
    ("row.personaPrompt", "unsure", 20),
    ("otherUnsureRules", "unsure", 12),
    ("row.toolResult", "notDarrell", 5),
    ("otherNotDarrellRules", "notDarrell", 13),
]
ONE_RULE_GROUPS = [g for g, _, _ in PLAN if "." in g]          # rules that form a group by themselves
TEXT_KEEP, PREV_KEEP = 20000, 3000                       # characters stored per row
WINDOW, WINDOW_KEEP = 4, 1500                            # messages each side, and characters stored per message


def allocate(total):
    """Scale the plan to `total` rows. Each group gets at least one row."""
    if total < len(PLAN):
        sys.exit(f"--rows must be at least {len(PLAN)}, one per group")
    exact = {g: n * total / 200 for g, _, n in PLAN}
    alloc = {g: int(x) for g, x in exact.items()}
    for g in sorted(exact, key=lambda g: exact[g] - alloc[g], reverse=True)[: total - sum(alloc.values())]:
        alloc[g] += 1
    for g in alloc:
        if alloc[g] == 0:
            alloc[max(alloc, key=alloc.get)] -= 1
            alloc[g] = 1
    return alloc


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--rows", type=int, default=200)
    ap.add_argument("--name", default=None, help="sample name; default sample<rows>")
    args = ap.parse_args()
    name = args.name or f"sample{args.rows}"
    out_dir = os.path.join(WH, "labels", name)
    if os.path.exists(os.path.join(out_dir, "rows.jsonl")):
        sys.exit(f"{out_dir}/rows.jsonl exists. Labels may point at it, so it is not replaced. Use another --name.")
    alloc = allocate(args.rows)

    con = duckdb.connect(DB, read_only=True)
    one_rule = "(" + ", ".join(f"'{g}'" for g in ONE_RULE_GROUPS) + ")"
    con.execute(f"""
        create temp table frame as
        select d.event_id, d.author, d.rule, e.product, e.session_id,
               case when d.rule in {one_rule} then d.rule
                    when d.author = 'darrell' then 'otherDarrellRules'
                    when d.author = 'unsure' then 'otherUnsureRules'
                    else 'otherNotDarrellRules' end as grp
        from human_decisions d
        join events e using (event_id)
        left join human_messages h on h.human_id = d.event_id
        where d.copy_of is null
          and (d.author = 'notDarrell' or (h.is_canonical and d.signal in {MESSAGES}))
          and length(trim(coalesce(case when d.author = 'notDarrell' then e.text else d.text_typed end, ''))) > 0""")
    con.execute("create temp table quota (grp varchar, n integer)")
    con.executemany("insert into quota values (?, ?)", list(alloc.items()))
    con.execute(f"""
        create temp table picked as
        select f.* from (select *, row_number() over (partition by grp order by md5(event_id || '{SEED}')) as rn
                         from frame) f
        join quota q using (grp) where f.rn <= q.n""")

    rows = con.execute(f"""
        select p.event_id, p.grp, d.author, d.rule, d.signal, e.product, e.session_id, e.session_title, e.seq,
               strftime(e.ts_utc, '%Y-%m-%d %H:%M') as local_time,
               case when d.author = 'notDarrell' then e.text else d.text_typed end as shown,
               h.prev_assistant_text
        from picked p
        join human_decisions d using (event_id)
        join events e using (event_id)
        left join human_messages h on h.human_id = p.event_id""").fetchall()
    cols = ["event_id", "grp", "author", "rule", "signal", "product", "session_id", "session_title", "seq",
            "local_time", "shown", "prev"]
    rows = [dict(zip(cols, r)) for r in rows]
    for r in rows:
        # Events set aside are not in human_messages, so find the model message before them here.
        if r["author"] == "notDarrell":
            hit = con.execute("""select text from events where product = ? and session_id = ? and seq < ?
                                 and role = 'assistant' and kind = 'message' and length(trim(coalesce(text, ''))) > 0
                                 order by seq desc limit 1""", [r["product"], r["session_id"], r["seq"]]).fetchall()
            r["prev"] = hit[0][0] if hit else None
        # The wider window: the 4 messages before and after, from both sides. Each user-side
        # message is kept, whatever the rules decided about it, and it is tagged by its side of
        # the conversation only. A window built from kept rows would show the labeler the verdicts.
        before, _, after = around_messages(con, r["product"], r["session_id"], r["seq"], WINDOW, counted_only=False)
        r["before"] = [{"who": "user" if role == "user" else "model", "text": text[-WINDOW_KEEP:], "chars": len(text)}
                       for _, role, _, text, _ in before]
        r["after"] = [{"who": "user" if role == "user" else "model", "text": text[:WINDOW_KEEP], "chars": len(text)}
                      for _, role, _, text, _ in after]
    # Mix the groups, so the position of a row says nothing about its group.
    rows.sort(key=lambda r: hashlib.md5((r["event_id"] + SEED + "order").encode()).hexdigest())

    os.makedirs(out_dir, exist_ok=True)
    with open(os.path.join(out_dir, "rows.jsonl"), "w") as shown, open(os.path.join(out_dir, "answerKey.jsonl"), "w") as key:
        for n, r in enumerate(rows, 1):
            text, prev = r["shown"], r["prev"] or ""
            shown.write(json.dumps({
                "n": n, "event_id": r["event_id"], "product": r["product"], "local_time": r["local_time"],
                "session_title": r["session_title"],
                "text": text[:TEXT_KEEP], "text_chars": len(text),
                "prev_model_text": prev[-PREV_KEEP:], "prev_chars": len(prev),
                "before": r["before"], "after": r["after"]}, ensure_ascii=False) + "\n")
            key.write(json.dumps({"event_id": r["event_id"], "group": r["grp"], "verdict": r["author"],
                                  "rule": r["rule"], "signal": r["signal"]}) + "\n")

    in_wh = {g: (n, s) for g, n, s in con.execute(
        "select grp, count(*), count(distinct product || '|' || session_id) from frame group by all").fetchall()}
    in_sample = {g: (n, s) for g, n, s in con.execute(
        "select grp, count(*), count(distinct product || '|' || session_id) from picked group by all").fetchall()}
    groups = [{"group": g, "verdict": v, "rowsInWarehouse": in_wh[g][0], "sessionsInWarehouse": in_wh[g][1],
               "rowsSampled": in_sample[g][0], "sessionsSampled": in_sample[g][1]} for g, v, _ in PLAN]
    info = {"name": name, "seed": SEED, "drawn": time.strftime("%Y-%m-%d %H:%M"),
            "warehouseBuilt": time.strftime("%Y-%m-%d %H:%M", time.localtime(os.path.getmtime(DB))),
            "rows": len(rows), "groups": groups,
            "rulesInWarehouse": dict(con.execute("select rule, count(*) from frame group by all order by 2 desc").fetchall())}
    with open(os.path.join(out_dir, "sampleInfo.json"), "w") as fh:
        json.dump(info, fh, indent=1)

    print(f"Sample '{name}': {len(rows)} rows, seed {SEED}, warehouse built {info['warehouseBuilt']}\n")
    print(f"{'group':<26}{'verdict':<12}{'in warehouse':>13}{'sampled':>9}{'sessions in sample':>20}")
    for g in groups:
        print(f"{g['group']:<26}{g['verdict']:<12}{g['rowsInWarehouse']:>13,}{g['rowsSampled']:>9}{g['sessionsSampled']:>20}")
    print(f"\nFiles written to {out_dir}/")
    print(f"Next: uv run python bin/labelSample.py --name {name}")


if __name__ == "__main__":
    main()
