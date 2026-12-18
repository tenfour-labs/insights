"""Write the appendix of the rules report: what every rule decided, with examples.

Run:  uv run python build/writeRulesReport.py
Output: ~/data/aiCorpus/warehouse/reports/rulesAppendix.md

The output quotes short pieces of real messages, so it is written to the data
folder (outside git), never into the code repository.
"""
import os, sys

import duckdb

sys.path.insert(0, os.path.dirname(__file__))
import humanRules

WH = os.path.expanduser("~/data/aiCorpus/warehouse")
OUT = os.path.join(WH, "reports/rulesAppendix.md")


def short(text, n=150):
    text = " ".join((text or "").split())
    return (text[:n] + " ...") if len(text) > n else text


def main():
    con = duckdb.connect(os.path.join(WH, "corpus.duckdb"), read_only=True)
    rows = con.execute("""
        select d.rule, d.author, d.signal, count(*) n, count(distinct e.product) products,
               string_agg(distinct e.product, ', ') product_list
        from human_decisions d join events e using (event_id)
        group by all order by n desc""").fetchall()
    lines = ["# Appendix - what each rule decided", "",
             "One block per rule. `verdict` is who the rule says wrote the event. Examples are cut to 150 characters.",
             "Rules that end in `unsure` are the ones most in need of your judgment.", ""]
    for rule, author, signal, n, _, plist in rows:
        desc = humanRules.RULES.get(rule, "(no description yet)")
        lines += [f"## `{rule}`", "", f"- What it says: {desc}", f"- Verdict: **{author}**, signal `{signal}`",
                  f"- Events: {n:,} in {plist}", "- Examples:"]
        ex = con.execute("""
            select * from (select e.product, e.text from human_decisions d join events e using (event_id)
                           where d.rule = ? and d.author = ? and e.text is not null and length(e.text) > 0)
            using sample reservoir(4 rows) repeatable (7)""", [rule, author]).fetchall()
        lines += [f"  - ({p}) {short(t)}" for p, t in ex] or ["  - (no text to show)"]
        lines.append("")
    spans = con.execute("""
        select s.rule, count(*) n, count(distinct h.human_id) msgs
        from human_messages h, (select human_id hid, unnest(from_json(removed_spans, '[{"rule":"varchar"}]')) s
                                from human_messages where removed_spans is not null) x
        where x.hid = h.human_id group by all order by n desc""").fetchall()
    lines += ["## Blocks removed from inside your messages", "",
              "| Rule | Blocks removed | Messages touched | What it removes |", "|---|---|---|---|"]
    for rule, n, msgs in spans:
        lines.append(f"| `{rule}` | {n:,} | {msgs:,} | {humanRules.RULES.get(rule, '')} |")
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    open(OUT, "w").write("\n".join(lines) + "\n")
    print(f"wrote {OUT}  ({len(rows)} rule and verdict pairs, from {len({r[0] for r in rows})} rules)")


if __name__ == "__main__":
    main()
