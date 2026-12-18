"""Label the sample by hand: one row per screen, one key per answer.

  uv run python bin/labelSample.py                     (sample200, labeler darrell; starts where you stopped)
  uv run python bin/labelSample.py --name dryRun10     (another sample)
  uv run python bin/labelSample.py --skipped           (go through the rows you skipped)
  uv run python bin/labelSample.py --row 12            (label one row again, by its row number)
  uv run python bin/labelSample.py --print-rows        (print each row as the screen shows it, for a second labeler)
  uv run python bin/labelSample.py --print-rows --one-message    (the same rows with one message of context
                                                                  in place of four, to measure what the window adds)

Question 1, each row:   m mine   n not mine   c cannot tell   s skip
Question 2, after "mine" (what the message does):
                        1 new request   2 correction   3 approval   4 refusal   5 answer   6 filler   c cannot tell   s skip
Other keys:             b back (within the rows of this run)   f more text, and the messages after
                        h label guide   q quit

Each finished row is saved at once to ~/data/aiCorpus/warehouse/labels/<name>/labels.<labeler>.jsonl,
so quitting loses nothing. The screen shows no rule and no verdict. One trace of the rules remains:
for a row the rules kept, the message is shown after the rules removed app-inserted blocks.
Draw the sample first with build/drawLabelSample.py. Score the labels with build/scoreLabels.py.
"""
import argparse, json, os, re, shutil, sys, textwrap, time

LABELS_DIR = os.path.expanduser("~/data/aiCorpus/warehouse/labels")
GUIDE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "docs", "labelGuide.md")
KEYS = {"m": "mine", "n": "notMine", "c": "cannotTell", "s": "skip"}
DOES_KEYS = {"1": "newRequest", "2": "correction", "3": "approval", "4": "refusal", "5": "answer", "6": "filler",
             "c": "cannotTell", "s": "skip"}
ASK_1 = "Did you send this yourself?   m mine   n not mine   c cannot tell   s skip   |   b back   f more   h guide   q quit"
ASK_2 = ("You said: mine. What does the message do?\n"
         "  1 new request   2 correction   3 approval   4 refusal   5 answer to the model   6 filler\n"
         "  c cannot tell   s skip   |   b back   f more   h guide   q quit")
TEXT_CHARS, TEXT_LINES = 1200, 22            # how much of the message one screen shows
PREV_CHARS, PREV_LINES = 500, 6              # how much of the message just before it
EARLIER_CHARS, EARLIER_LINES = 240, 3        # how much of each of the 3 messages before that
MORE_CHARS, MORE_LINES = 6000, 120           # the message, after pressing f
MORE_WINDOW_CHARS, MORE_WINDOW_LINES = 1500, 20      # each message around it, after pressing f
PRODUCT_NAMES = {"gymLedger": "Claude Code (text kept by the July 2026 database)",
                 "tokenDashboard": "Claude Code (text kept by the usage dashboard)"}
CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f\x9b]")   # escape codes in tool output would garble the terminal


def wrapped(text, width, max_lines, from_end=False):
    lines = []
    for para in CONTROL.sub("", text.replace("\t", "    ")).splitlines():
        lines += textwrap.wrap(para, width, replace_whitespace=False, drop_whitespace=False) or [""]
    cut = len(lines) > max_lines
    lines = lines[-max_lines:] if from_end else lines[:max_lines]
    return "\n".join("  " + ln for ln in lines), cut


def speaker(msg):
    # The side of the conversation, as the product stored it. A user-side message can come from
    # you, the app, a script, or another agent, and the screen does not say which.
    return "MODEL" if msg["who"] == "model" else "USER SIDE"


def part_of(shown, chars, end=True):
    return f"{'last' if end else 'first'} {shown:,} of {chars:,} characters" if chars > shown else "complete"


def context_one_message(row, width):
    """The model's most recent message before the row, and nothing else."""
    if not row["prev_chars"]:
        return ["MODEL, JUST BEFORE: none. The message opened the conversation, or the record kept no model text."]
    body, _ = wrapped(row["prev_model_text"][-PREV_CHARS:], width - 2, PREV_LINES, from_end=True)
    return [f"MODEL, JUST BEFORE ({part_of(PREV_CHARS, row['prev_chars'])})", body]


def context_window(row, width, more):
    """Up to 4 messages before the row, from both speakers. The 3 earlier ones are cut shorter."""
    before = row["before"]
    if not before:
        return ["BEFORE: nothing. The message opened the conversation, or the record kept no earlier text."]
    out = ["BEFORE. USER SIDE marks your side of the conversation: you, the app, a script, or an agent sent it."]
    if len(before) > 1:
        chars, lines = (MORE_WINDOW_CHARS, MORE_WINDOW_LINES) if more else (EARLIER_CHARS, EARLIER_LINES)
        out.append(f"EARLIER, oldest first (each cut to its last {chars:,} characters)")
        for msg in before[:-1]:
            cut = "... " if msg["chars"] > chars else ""
            out.append(wrapped(f"{speaker(msg)}: {cut}{msg['text'][-chars:]}", width - 2, lines, from_end=True)[0])
    last = before[-1]
    chars, lines = (MORE_WINDOW_CHARS, MORE_WINDOW_LINES) if more else (PREV_CHARS, PREV_LINES)
    out.append(f"{speaker(last)}, JUST BEFORE ({part_of(chars, last['chars'])})")
    out.append(wrapped(last["text"][-chars:], width - 2, lines, from_end=True)[0])
    return out


def screen(row, total, width, more=False, counts=None, one_message=False):
    """The text of one screen. The terminal and --print-rows both use it, so each labeler sees the same thing."""
    bar = "-" * width
    head = f"Row {row['n']} of {total}"
    if counts:
        head += f"  |  {counts[0]} labeled, {counts[1]} skipped"
    out = [head, f"{PRODUCT_NAMES.get(row['product'], row['product'])}  |  {row['local_time'] or 'no date kept'} local time"
           f"  |  {row['session_title'] or '(no title)'}", bar]
    out += context_one_message(row, width) if one_message else context_window(row, width, more)
    out.append(bar)
    chars, lines = (MORE_CHARS, MORE_LINES) if more else (TEXT_CHARS, TEXT_LINES)
    body, cut = wrapped(row["text"][:chars], width - 2, lines)
    if cut or row["text_chars"] > chars:
        part = f"first part of {row['text_chars']:,} characters" + ("" if more else "; f shows more")
    else:
        part = "complete"
    out += [f"THE MESSAGE ({part})", body, bar]
    if more and not one_message:
        if row["after"]:
            out.append(f"AFTER, in order (each cut to its first {MORE_WINDOW_CHARS:,} characters)")
            for msg in row["after"]:
                cut = " ..." if msg["chars"] > MORE_WINDOW_CHARS else ""
                out.append(wrapped(f"{speaker(msg)}: {msg['text'][:MORE_WINDOW_CHARS]}{cut}", width - 2, MORE_WINDOW_LINES)[0])
        else:
            out.append("AFTER: nothing. The conversation ended here, or the record kept no later text.")
        out.append(bar)
    return "\n".join(out)


def read_key():
    """One key press. Reads a plain character when input is piped, which lets a script drive a test."""
    if not sys.stdin.isatty():
        while True:
            ch = sys.stdin.read(1)
            if ch == "" or not ch.isspace():
                return ch or "q"
    import termios, tty
    fd = sys.stdin.fileno()
    old = termios.tcgetattr(fd)
    try:
        tty.setcbreak(fd)
        ch = sys.stdin.read(1)
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old)
    return "q" if ch in ("\x03", "\x04") else ch.lower()


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--name", default="sample200")
    ap.add_argument("--labeler", default="darrell")
    ap.add_argument("--skipped", action="store_true")
    ap.add_argument("--row", type=int)
    ap.add_argument("--print-rows", action="store_true")
    ap.add_argument("--one-message", action="store_true")
    args = ap.parse_args()
    folder = os.path.join(LABELS_DIR, args.name)
    rows_path = os.path.join(folder, "rows.jsonl")
    if not os.path.exists(rows_path):
        sys.exit(f"No sample at {rows_path}. Draw one: uv run python build/drawLabelSample.py")
    rows = [json.loads(line) for line in open(rows_path)]
    total = len(rows)

    if args.print_rows:
        for row in rows:
            print(f"=== id {row['event_id']} ===")
            print(screen(row, total, 100, one_message=args.one_message) + "\n")
        return
    if args.one_message:
        sys.exit("--one-message works with --print-rows only. Hand labeling always shows the four-message window.")

    labels_path = os.path.join(folder, f"labels.{args.labeler}.jsonl")
    labels = {}                                     # event_id -> (label, what the message does)
    if os.path.exists(labels_path):
        for line in open(labels_path):
            rec = json.loads(line)
            labels[rec["event_id"]] = (rec["label"], rec.get("does"))      # the latest line for a row wins
    is_skip = lambda v: "skip" in v
    if args.row:
        todo = [r for r in rows if r["n"] == args.row]
    else:
        todo = [r for r in rows if (is_skip(labels.get(r["event_id"], ())) if args.skipped else r["event_id"] not in labels)]
    tty_out = sys.stdout.isatty()
    guide_1, guide_2 = open(GUIDE).read().split("## Question 2", 1)
    guide_2 = "## Question 2" + guide_2

    def clear():
        if tty_out:
            sys.stdout.write("\033[2J\033[H")

    def page(text, then):
        clear()
        print(text.rstrip() + f"\n\nPress any key {then}.")
        return read_key()

    if not todo:
        print(f"Nothing left to label in '{args.name}' for labeler '{args.labeler}'.")
    elif not labels and not args.row:
        if page(guide_1, "for question 2") == "q" or page(guide_2, "to start. Press h at any row to see the guide again") == "q":
            return

    i, done_here = 0, 0
    with open(labels_path, "a") as out:
        while 0 <= i < len(todo):
            row, more, question, key = todo[i], False, 1, ""
            shown_at = time.time()
            while True:
                width = min(shutil.get_terminal_size((100, 40)).columns, 110)
                clear()
                counts = (sum(not is_skip(v) for v in labels.values()), sum(is_skip(v) for v in labels.values()))
                print(screen(row, total, width, more, counts))
                print(ASK_1 if question == 1 else ASK_2)
                key = read_key()
                if key == "f":
                    more = not more
                elif key == "h":
                    page(guide_1 if question == 1 else guide_2, "to go back to the row")
                elif key == "b" and question == 2:
                    question = 1
                elif key in ("b", "q"):
                    break
                elif question == 1 and KEYS.get(key) == "mine":
                    question = 2
                elif (question == 1 and key in KEYS) or (question == 2 and key in DOES_KEYS):
                    break
            if key == "q":
                break
            if key == "b":
                i = max(0, i - 1)
                continue
            rec = {"event_id": row["event_id"], "label": KEYS[key] if question == 1 else "mine"}
            if question == 2:
                rec["does"] = DOES_KEYS[key]
            labels[row["event_id"]] = (rec["label"], rec.get("does"))
            out.write(json.dumps({**rec, "labeler": args.labeler, "at": time.strftime("%Y-%m-%dT%H:%M:%S"),
                                  "seconds": round(time.time() - shown_at, 1)}) + "\n")
            out.flush()
            i += 1
            done_here += 1

    if todo:
        clear()
    judged = sum(not is_skip(v) for v in labels.values())
    skipped = sum(is_skip(v) for v in labels.values())
    print(f"Saved to {labels_path}")
    print(f"{judged} of {total} rows labeled, {skipped} skipped, {total - len(labels)} not seen yet. "
          f"Rows saved in this run: {done_here}.")
    if total - len(labels):
        print(f"Continue later with the same command: uv run python bin/labelSample.py --name {args.name}")
    elif skipped:
        print(f"Go through the skipped rows: uv run python bin/labelSample.py --name {args.name} --skipped")
    print(f"See the scores: uv run python build/scoreLabels.py --name {args.name}")


if __name__ == "__main__":
    main()
