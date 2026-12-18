"""Score real model replies from the warehouse against house rules 1 to 3.

  cd ~/projects/active/corpus-warehouse/v2 && uv run python course/examples/houseStyleTask/measureRealReplies.py

For each of your prompts, takes the model's last reply before your next message
(`reply_final_text`) and applies the same rule checks the task verifier uses.
Prints the share of replies that break each rule, by product and half-year.
This is a measurement of past behavior, not a model benchmark: the replies were
written under whatever instructions were active at the time.
"""
import os, sys
from collections import defaultdict

import duckdb

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "tests"))
from checkUpdate import check_rules

con = duckdb.connect(os.path.expanduser("~/data/aiCorpus/warehouse/corpus.duckdb"), read_only=True)
rows = con.execute("""
    select product, year(ts_utc) || case when month(ts_utc) <= 6 then ' H1' else ' H2' end as half, reply_final_text
    from human_messages
    where author = 'darrell' and signal = 'prompt' and is_canonical and ts_utc is not null
      and reply_final_text is not null and length(reply_final_text) between 200 and 20000""").fetchall()
stats = defaultdict(lambda: defaultdict(int))
for product, half, text in rows:
    r = check_rules(text)
    s = stats[(half, product)]
    s["n"] += 1
    for k, v in r.items():
        s[k] += 0 if v else 1
    s["any"] += 0 if all(r.values()) else 1
print(f"{'period':8} {'product':12} {'replies':>8} {'em dash':>10} {'banned word':>12} {'list > 5':>9} {'any rule':>9}")
for (half, product), s in sorted(stats.items()):
    if s["n"] < 50:
        continue
    pct = lambda k: f"{100 * s[k] / s['n']:.0f}%"
    print(f"{half:8} {product:12} {s['n']:>8} {pct('noEmDash'):>10} {pct('noBannedWords'):>12} {pct('listsAtMostFive'):>9} {pct('any'):>9}")

# Second table: only replies sent on this Mac after 2026-08-25, the day both rules entered the
# global instruction file (git history of agentOS/master/AGENTS.md). These replies were written
# with the rules loaded, so the table shows how often a rule was broken despite being given.
rows = con.execute("""
    select product, coalesce(model_after, '(model not recorded)') as model, reply_final_text
    from human_messages
    where author = 'darrell' and signal = 'prompt' and is_canonical and host = 'mac'
      and product in ('claudeCode', 'codex') and ts_utc >= timestamp '2026-08-26'
      and reply_final_text is not null and length(reply_final_text) between 200 and 20000""").fetchall()
stats = defaultdict(lambda: defaultdict(int))
for product, model, text in rows:
    r = check_rules(text)
    for key in ((product, "all models"), (product, model)):
        s = stats[key]
        s["n"] += 1
        for k, v in r.items():
            s[k] += 0 if v else 1
        s["any"] += 0 if all(r.values()) else 1
print("\nReplies written with the rules loaded (this Mac, after 2026-08-25)")
print(f"{'product':12} {'model':22} {'replies':>8} {'em dash':>10} {'banned word':>12} {'list > 5':>9}")
for (product, model), s in sorted(stats.items(), key=lambda kv: (kv[0][0], -kv[1]["n"])):
    if s["n"] < 40:
        continue
    pct = lambda k: f"{100 * s[k] / s['n']:.0f}%"
    print(f"{product:12} {model:22} {s['n']:>8} {pct('noEmDash'):>10} {pct('noBannedWords'):>12} {pct('listsAtMostFive'):>9}")
