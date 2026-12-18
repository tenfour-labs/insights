"""Compare hand labels with the rule verdicts, and compare labelers with each other.

Run:  uv run python build/scoreLabels.py                   (sample200)
      uv run python build/scoreLabels.py --name dryRun10

Reads, from ~/data/aiCorpus/warehouse/labels/<name>/:
  answerKey.jsonl, sampleInfo.json, rows.jsonl    written by build/drawLabelSample.py
  labels.<labeler>.jsonl                          one file per labeler; the latest line for a row wins

Prints counts only, with no message text:
  1. First label (who sent it), per labeler and per rule: rows labeled, how the labels fell,
     agreement with the rule's verdict, and a 95% range that widens as the number of labels
     shrinks. A rule with fewer than 20 decided labels is marked "too few".
  2. Per labeler, for each verdict: the estimate for the whole warehouse, with each group
     weighted by its real size.
  3. Second label (what the message does), per labeler: the spread of values over the rows that
     labeler marked mine. No rule decides this label, so there is no verdict to compare with.
  4. For each pair of labelers and for each label: raw agreement and Cohen's kappa.
Writes the same tables, plus the rows behind the disagreements (text cut to 300 characters), to
~/data/aiCorpus/warehouse/reports/labelScore.<name>.md, outside git.

How the numbers are made
  - "Decided" first labels are `mine` and `notMine`. `cannotTell` and `skip` are counted and
    shown, and left out of each rate.
  - Range for one rule: the Wilson score interval, 95%.
  - Range for the whole warehouse: each group gets weight (rows in warehouse / total). The
    estimate is the weighted sum of the group rates. For its lower end, take each group's
    distance from its rate down to the low end of its Wilson range, multiply by the weight,
    square, add the groups up, and take the square root. The upper end uses the distances up.
    An independent review on 2026-11-12 found an earlier, simulated range too narrow.
  - Cohen's kappa = (observed agreement - agreement expected by chance) / (1 - agreement
    expected by chance), over the rows both labelers judged. Its range comes from 2,000
    resamples of those rows, drawn with a fixed seed per pair.
"""
import argparse, glob, json, math, os, random, statistics, sys

WH = os.path.expanduser("~/data/aiCorpus/warehouse")
MIN_DECIDED = 20
SHORT = 25                                   # a "short message" has this many characters or fewer
LABELS = ("mine", "notMine", "cannotTell")
LABEL_HEADS = {"mine": "mine", "notMine": "not mine", "cannotTell": "cannot tell"}
DOES = ("newRequest", "correction", "approval", "refusal", "answer", "filler", "cannotTell")
DOES_HEADS = {"newRequest": "new", "correction": "corr", "approval": "appr", "refusal": "refu", "answer": "answ",
              "filler": "fill", "cannotTell": "can't"}
DOES_NAMES = {"newRequest": "new request", "correction": "correction", "approval": "approval", "refusal": "refusal",
              "answer": "answer to the model", "filler": "filler", "cannotTell": "cannot tell"}
VERDICT_AS_LABEL = {"darrell": "mine", "notDarrell": "notMine", "unsure": "cannotTell"}
HUMAN = "darrell"


def wilson(k, n, z=1.96):
    p = k / n
    centre = (p + z * z / (2 * n)) / (1 + z * z / n)
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / (1 + z * z / n)
    return max(0.0, centre - half), min(1.0, centre + half)


def pct(x):
    return f"{100 * x:.0f}%"


def rate_cells(k, n):
    """Rate, 95% range, and whether the labels are enough to judge."""
    if n == 0:
        return "-", "-", "too few"
    lo, hi = wilson(k, n)
    return pct(k / n), f"{pct(lo)} to {pct(hi)}", "yes" if n >= MIN_DECIDED else "too few"


def weighted(groups):
    """groups: (rows in warehouse, hits, decided labels) per group. Returns the weighted rate and its 95% range."""
    total = sum(N for N, _, _ in groups)
    point = sum(N * k / n for N, k, n in groups) / total
    down = up = 0.0
    for N, k, n in groups:
        lo, hi = wilson(k, n)
        down += (N / total * (k / n - lo)) ** 2
        up += (N / total * (hi - k / n)) ** 2
    return point, max(0.0, point - math.sqrt(down)), min(1.0, point + math.sqrt(up)), total


def kappa(pairs, cats):
    n = len(pairs)
    po = sum(a == b for a, b in pairs) / n
    pe = sum((sum(a == c for a, _ in pairs) / n) * (sum(b == c for _, b in pairs) / n) for c in cats)
    return po, pe, (po - pe) / (1 - pe) if pe < 1 else float("nan")


def kappa_block(name_a, name_b, pairs, cats, heads, rng, out):
    n = len(pairs)
    if n == 0:
        out(f"{name_a} and {name_b}: no row has this label from both.")
        return
    po, pe, k = kappa(pairs, cats)
    # A resample where both labelers use one value has no kappa. Drop those before sorting.
    boots = [kappa([pairs[rng.randrange(n)] for _ in range(n)], cats)[2] for _ in range(2000)]
    boots = sorted(b for b in boots if not math.isnan(b))
    widths = [max(len(heads[c]) + 2, 7) for c in cats]
    out(f"{name_a} (down) and {name_b} (across), {n} rows that both judged:")
    out(f"  {'':<14}" + "".join(f"{heads[c]:>{w}}" for c, w in zip(cats, widths)) + f"{'total':>8}")
    for a in cats:
        cells = [sum(1 for x, y in pairs if x == a and y == b) for b in cats]
        out(f"  {a:<14}" + "".join(f"{v:>{w}}" for v, w in zip(cells, widths)) + f"{sum(cells):>8}")
    cols = [sum(1 for _, y in pairs if y == b) for b in cats]
    out(f"  {'total':<14}" + "".join(f"{v:>{w}}" for v, w in zip(cols, widths)) + f"{n:>8}")
    out(f"  observed agreement = {po:.3f} ({round(po * n)} of {n} rows)   agreement expected by chance = {pe:.3f}")
    if math.isnan(k):
        out("  kappa: not defined, because both labelers used one value for all rows.")
    else:
        out(f"  kappa = ({po:.3f} - {pe:.3f}) / (1 - {pe:.3f}) = {k:.2f}"
            + (f"   (95% range {boots[int(0.025 * len(boots))]:.2f} to {boots[int(0.975 * len(boots)) - 1]:.2f})" if boots else ""))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--name", default="sample200")
    args = ap.parse_args()
    folder = os.path.join(WH, "labels", args.name)
    if not os.path.exists(os.path.join(folder, "answerKey.jsonl")):
        sys.exit(f"No sample at {folder}. Draw one: uv run python build/drawLabelSample.py")
    key, rows_shown = {}, {}
    for line in open(os.path.join(folder, "answerKey.jsonl")):
        rec = json.loads(line)
        key[rec["event_id"]] = rec
    for line in open(os.path.join(folder, "rows.jsonl")):
        rec = json.loads(line)
        rows_shown[rec["event_id"]] = rec
    info = json.load(open(os.path.join(folder, "sampleInfo.json")))
    rule_rows = info["rulesInWarehouse"]

    labelers, does, notes, seconds, problems = {}, {}, {}, {}, []
    for path in sorted(glob.glob(os.path.join(folder, "labels.*.jsonl"))):
        who = os.path.basename(path)[len("labels."):-len(".jsonl")]
        labelers[who], does[who], notes[who], seconds[who] = {}, {}, {}, {}
        for i, line in enumerate(open(path), 1):
            try:
                rec = json.loads(line)
                eid, label = rec["event_id"], rec["label"]
            except (ValueError, KeyError):
                problems.append(f"{who}: line {i} is not a label record")
                continue
            second = rec.get("does") if label == "mine" else None
            if eid not in key:
                problems.append(f"{who}: line {i} has an id that is not in the sample")
            elif label not in LABELS + ("skip",):
                problems.append(f"{who}: line {i} has an unknown first label '{label}'")
            elif second is not None and second not in DOES + ("skip",):
                problems.append(f"{who}: line {i} has an unknown second label '{second}'")
            else:
                labelers[who][eid], does[who][eid] = label, second
                notes[who][eid], seconds[who][eid] = rec.get("why"), rec.get("seconds")
    order = sorted(labelers, key=lambda w: (w != HUMAN, w))

    lines = []
    out = lines.append
    # One fixed seed per estimate, so a number does not move when another labeler's file appears.
    seeded = lambda *parts: random.Random("20261112|" + "|".join(parts))
    out(f"Sample '{args.name}': {info['rows']} rows, drawn {info['drawn']} from the warehouse built {info['warehouseBuilt']}.")
    if HUMAN not in labelers:
        out(f"Labeler {HUMAN}: PENDING. No labels yet. Start: uv run python bin/labelSample.py --name {args.name}")
    for who in order:
        judged = sum(v != "skip" for v in labelers[who].values())
        out(f"Labeler {who}: {judged} of {info['rows']} rows labeled"
            + (f", {len(labelers[who]) - judged} skipped" if len(labelers[who]) > judged else "")
            + (f", {info['rows'] - len(labelers[who])} not seen yet" if len(labelers[who]) < info["rows"] else "") + ".")
    for p in problems[:10]:
        out("PROBLEM  " + p)
    out("")
    out("A range is the 95% range for the true rate, given how many rows were labeled (Wilson score interval).")
    out(f"'too few' marks fewer than {MIN_DECIDED} decided labels. At 20 labels and 90% agreement the range still runs from 70% to 97%.")

    sections = [("darrell", "mine", "Rows the rules count as yours (verdict darrell). Agreement = the labeler said 'mine'.", "agreement"),
                ("unsure", "mine", "Prompts the rules could not decide (verdict unsure). The split of the labels is the finding.", "share mine"),
                ("notDarrell", "notMine", "Events the rules set aside (verdict notDarrell). Agreement = the labeler said 'not mine'.", "agreement")]
    for who in order:
        lab = labelers[who]
        out("")
        out(f"==================== Labeler: {who} ====================")
        times = [s for s in seconds[who].values() if isinstance(s, (int, float)) and s > 0]
        if times:
            out(f"Time: median {statistics.median(times):.0f} seconds per row, "
                f"{sum(min(s, 120) for s in times) / 60:.0f} minutes in total (a row left open counts as 2 minutes at most).")
        for num, (verdict, hit, title, rate_name) in enumerate(sections, 1):
            out("")
            out(f"{num}. {title}")
            out(f"  {'rule or group':<40}{'in warehouse':>13}{'labeled':>9}{'mine':>6}{'not mine':>10}{'cannot tell':>13}"
                f"{rate_name:>12}{'95% range':>14}{'enough?':>9}")

            def row(name, ids, in_wh):
                c = {x: sum(1 for e in ids if lab.get(e) == x) for x in LABELS}
                decided = c["mine"] + c["notMine"]
                rate, rng_txt, enough = rate_cells(c[hit], decided)
                out(f"  {name:<40}{in_wh:>13,}{sum(c.values()):>9}{c['mine']:>6}{c['notMine']:>10}{c['cannotTell']:>13}"
                    f"{rate:>12}{rng_txt:>14}{enough:>9}")
                return c[hit], decided

            by_rule = {}
            for e, k in key.items():
                if k["verdict"] == verdict:
                    by_rule.setdefault(k["rule"], []).append(e)
            for rule in sorted(by_rule, key=lambda r: -len(by_rule[r])):
                row(rule, by_rule[rule], rule_rows[rule])
            est, thin, unjudged = [], [], []
            for g in info["groups"]:
                if g["verdict"] != verdict:
                    continue
                ids = [e for e, k in key.items() if k["group"] == g["group"]]
                if g["group"].startswith("other"):
                    k_hit, decided = row(f"{g['group']}, combined", ids, g["rowsInWarehouse"])
                else:
                    k_hit = sum(1 for e in ids if lab.get(e) == hit)
                    decided = sum(1 for e in ids if lab.get(e) in ("mine", "notMine"))
                if decided:
                    est.append((g["rowsInWarehouse"], k_hit, decided))
                else:
                    unjudged.append(g["group"])
                if 0 < decided < MIN_DECIDED:
                    thin.append(g["group"])
            if unjudged:
                out(f"  Whole warehouse: no estimate yet. Groups with no decided label: {', '.join(unjudged)}.")
                continue
            point, lo, hi, total = weighted(est)
            if thin:
                out(f"  Groups with too few labels, which widen the range below: {', '.join(thin)}.")
            if verdict == "unsure":
                out(f"  Whole warehouse, groups weighted by size: of {total:,} unsure prompts, an estimated {pct(point)} "
                    f"are yours (95% range {pct(lo)} to {pct(hi)}), about {point * total:,.0f} rows ({lo * total:,.0f} to {hi * total:,.0f}).")
            else:
                what = "messages counted as yours" if verdict == "darrell" else "events set aside"
                wrong = "not yours" if verdict == "darrell" else "yours"
                out(f"  Whole warehouse, groups weighted by size: of {total:,} {what}, the labels agree with the rules on an "
                    f"estimated {100 * point:.1f}% (95% range {100 * lo:.1f}% to {100 * hi:.1f}%).")
                out(f"  That leaves about {(1 - point) * total:,.0f} rows the labeler would call {wrong} "
                    f"(95% range {(1 - hi) * total:,.0f} to {(1 - lo) * total:,.0f}).")

        # The second label has no rule verdict behind it, so the finding is the spread of values.
        mine = [e for e in key if lab.get(e) == "mine"]
        second = [e for e in mine if does[who].get(e) in DOES]
        out("")
        if not second:
            out("4. What the message does (second label): this labeler gave none.")
            continue
        out(f"4. What the message does (second label), over the {len(second)} rows this labeler marked mine"
            + (f"; {len(mine) - len(second)} more have no second label" if len(mine) > len(second) else "") + ".")
        short = [e for e in second if rows_shown[e]["text_chars"] <= SHORT]
        out(f"  {'value':<22}{'rows':>6}{'share':>8}{f'of them {SHORT} characters or fewer':>36}")
        for d in DOES:
            n_d = sum(1 for e in second if does[who][e] == d)
            out(f"  {DOES_NAMES[d]:<22}{n_d:>6}{pct(n_d / len(second)):>8}{sum(1 for e in short if does[who][e] == d):>36}")
        out(f"  {'total':<22}{len(second):>6}{'':>8}{len(short):>36}")
        out("  The sample holds extra rows from Claude Code and Codex rules chosen for additional review, so this spread describes the sample only.")

    out("")
    out("==================== Agreement between labelers ====================")
    out("Kappa is computed on the sample, which holds extra rows from doubtful rules. It describes these rows only.")
    out("Scale used by convention (Landis and Koch, 1977): 0.41 to 0.60 moderate, 0.61 to 0.80 substantial, above 0.80 almost perfect.")
    pairs_done = False
    for i, a in enumerate(order):
        for b in order[i + 1:]:
            both = [(labelers[a][e], labelers[b][e]) for e in key
                    if labelers[a].get(e) in LABELS and labelers[b].get(e) in LABELS]
            out("")
            out(f"-- {a} and {b}: first label (who sent it) --")
            kappa_block(a, b, both, LABELS, LABEL_HEADS, seeded(a, b, 'first'), out)
            both = [(does[a][e], does[b][e]) for e in key if does[a].get(e) in DOES and does[b].get(e) in DOES]
            out(f"-- {a} and {b}: second label (what the message does), rows both marked mine --")
            kappa_block(a, b, both, DOES, DOES_HEADS, seeded(a, b, 'second'), out)
            pairs_done = True
    if HUMAN not in labelers:
        out("")
        out(f"{HUMAN} and each other labeler: PENDING. Both kappas between you and the agent passes print here once you have labeled.")
    elif not pairs_done:
        out("")
        out("Only one labeler has labels, so no kappa between labelers yet.")
    for who in order:
        both = [(VERDICT_AS_LABEL[key[e]["verdict"]], labelers[who][e]) for e in key if labelers[who].get(e) in LABELS]
        out("")
        out("-- The rule file treated as a labeler (darrell = mine, notDarrell = not mine, unsure = cannot tell) --")
        kappa_block("rules", who, both, LABELS, LABEL_HEADS, seeded("rules", who), out)

    print("\n".join(lines))

    # The report with examples quotes message text, so it goes to the data folder.
    def example(e, who):
        r, k = rows_shown[e], key[e]
        text = " ".join(r["text"][:300].split())
        second = f" / {does[who][e]}" if does[who].get(e) else ""
        why = f" | labeler's note: {notes[who][e]}" if notes[who].get(e) else ""
        return (f"- row {r['n']} | `{e}` | {k['rule']} | {r['product']} | {r['local_time']} | label **{labelers[who][e]}{second}**{why}\n"
                f"  > {text}{' ...' if r['text_chars'] > 300 else ''}")

    by_n = lambda e: rows_shown[e]["n"]
    rep = [f"# Label scores for sample '{args.name}'", "",
           "Written by `build/scoreLabels.py`. This file quotes message text, so it stays in the data folder.", "",
           "```", *lines, "```", ""]
    for who in order:
        lab = labelers[who]
        against = [e for e, k in key.items() if (k["verdict"], lab.get(e)) in (("darrell", "notMine"), ("notDarrell", "mine"))]
        rep += [f"## Labeler {who}: rows where the first label goes against the rule's verdict ({len(against)})", ""]
        rep += [example(e, who) for e in sorted(against, key=lambda e: (key[e]["rule"], by_n(e)))] or ["None."]
        rep.append("")
        for label in LABELS:
            hits = [e for e, k in key.items() if k["verdict"] == "unsure" and lab.get(e) == label]
            rep += [f"## Labeler {who}: unsure prompts labeled {label} ({len(hits)})", ""]
            rep += [example(e, who) for e in sorted(hits, key=lambda e: (key[e]["rule"], by_n(e)))] or ["None."]
            rep.append("")
        short = [e for e in key if does[who].get(e) in DOES and rows_shown[e]["text_chars"] <= SHORT]
        if short:
            rep += [f"## Labeler {who}: messages of {SHORT} characters or fewer, by what they do ({len(short)})", ""]
            rep += [example(e, who) for e in sorted(short, key=lambda e: (does[who][e], by_n(e)))]
            rep.append("")
    for i, a in enumerate(order):
        for b in order[i + 1:]:
            diff = [e for e in key if labelers[a].get(e) in LABELS and labelers[b].get(e) in LABELS
                    and labelers[a][e] != labelers[b][e]]
            diff2 = [e for e in key if does[a].get(e) in DOES and does[b].get(e) in DOES and does[a][e] != does[b][e]]
            for title, ids in ((f"## Rows where {a} and {b} gave different first labels ({len(diff)})", diff),
                               (f"## Rows both marked mine where {a} and {b} differ on what the message does ({len(diff2)})", diff2)):
                rep += [title, ""]
                for e in sorted(ids, key=by_n):
                    second = f" / {does[b][e]}" if does[b].get(e) else ""
                    rep.append(example(e, a) + f"\n  {b} said **{labelers[b][e]}{second}**"
                               + (f" | note: {notes[b][e]}" if notes[b].get(e) else ""))
                rep.append("" if ids else "None.\n")
    report = os.path.join(WH, "reports", f"labelScore.{args.name}.md")
    with open(report, "w") as fh:
        fh.write("\n".join(rep) + "\n")
    print(f"\nReport with the rows behind these counts (quotes message text, outside git): {report}")


if __name__ == "__main__":
    main()
