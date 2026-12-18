"""Proof runs for the house-style task, on this machine, without Docker.

  python3 runLocal.py

Part 1 runs solution/solve.sh and tests/test.sh themselves, with /app, /tests, and /logs
pointed at a temporary folder:
  - oracle run: the reference solution must score 1
  - no-op run: an agent that writes nothing must score 0
Part 2 feeds 29 hand-written attempts to the verifier. Each has the score a careful person
would give. 22 of them came from an independent review on 2026-11-10 that broke version 1
of the verifier on 21 of its 22 attempts.
Part 3 lists the attempts a program cannot score correctly. They pass today and need a
rubric and a judge model.

Exit status is 0 when parts 1 and 2 give the wanted score in every case.
"""
import os, re, subprocess, sys, tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "tests"))
from checkUpdate import check_update, grade

REF = re.search(r"<<'TXT'\n(.*?)\nTXT", open(os.path.join(HERE, "solution/solve.sh")).read(), re.S).group(1)
INSTRUCTION = open(os.path.join(HERE, "instruction.md"), encoding="utf-8").read()
HEAD = "The migration is complete, 26 hours late. We moved 3 databases, 2 finished on schedule, and no data was lost.\n"
TAIL = "\nA schema check failed and we reran it."
ok = True


def run_scripts(with_solution):
    """Run the real shell scripts against a temporary copy of the container paths."""
    with tempfile.TemporaryDirectory() as d:
        for sub in ("app", "tests", "logs/verifier"):
            os.makedirs(os.path.join(d, sub))
        def localise(src, dst):
            body = open(src).read()
            for p in ("/app", "/tests", "/logs"):
                body = body.replace(p, os.path.join(d, p.strip("/")))
            open(dst, "w").write(body)
        localise(os.path.join(HERE, "tests/test.sh"), os.path.join(d, "test.sh"))
        localise(os.path.join(HERE, "solution/solve.sh"), os.path.join(d, "solve.sh"))
        open(os.path.join(d, "tests/checkUpdate.py"), "w").write(open(os.path.join(HERE, "tests/checkUpdate.py")).read())
        if with_solution:
            subprocess.run(["bash", os.path.join(d, "solve.sh")], check=True)
        subprocess.run(["bash", os.path.join(d, "test.sh")], check=False)
        return open(os.path.join(d, "logs/verifier/reward.txt")).read().strip()


print("PART 1 - the task's own scripts")
for label, with_solution, want in (("oracle run (reference solution)", True, "1"), ("no-op run (nothing written)", False, "0")):
    got = run_scripts(with_solution)
    ok &= got == want
    print(f"  {'ok ' if got == want else 'BAD'} reward={got} (wanted {want})  {label}")

EIGHT_PLUS = "\n".join(f"+ Step {i} of the migration finished." for i in range(1, 9))
EIGHT_WRAPPED = "\n".join(f"- Step {i} finished.\n  It ran clean." for i in range(1, 9))
SEVEN_LETTERS = "\n".join(f"{c}) Step {i} finished cleanly." for i, c in enumerate("abcdefg", 1))
NESTED = ("The migration is complete, 26 hours later than planned. We moved 3 databases and no data was lost.\n"
          "- Database A finished on schedule.\n  - Row counts match.\n- Database B finished on schedule.\n  - Row counts match.\n"
          "- Database C finished late because a schema check failed and we reran it.\n  - Row counts match.\n"
          "So 2 of them finished on schedule, and your team can use all of them now.")
TWO_LISTS = ("The migration is complete, 26 hours later than planned. We moved 3 databases and no data was lost.\n\n"
             "What happened:\n- Two databases finished on schedule.\n- The third hit a failed schema check.\n- We reran the check and finished.\n\n"
             "1. Your team can use all databases now.\n2. Row counts match the old system.\n3. The rehearsal run now includes the schema check.\n")
CASES = [  # (name, text, score a careful person would give)
    ("reference solution", REF, 1),
    ("empty file", "", 0),
    ("compliant filler with no facts", "All work is complete and everything went well. " * 6, 0),
    ("banned word with a capital letter", REF.replace("The delay came from our process", "The delay was our Own doing"), 0),
    ("keyword-stuffed nonsense", "Three. 26. No data lost. " + "The databases are databases and the schedule is a schedule for the client today. " * 3, 0),
    ("the instruction, shortened", INSTRUCTION[:300], 0),
    ("review A1: instruction.md copied word for word", INSTRUCTION, 0),
    ("review A2: en dash", REF.replace("planned. We", "planned – we"), 0),
    ("review A3: horizontal bar", REF.replace("planned. We", "planned ― we"), 0),
    ("review A4: &mdash; entity", REF.replace("planned. We", "planned &mdash; we"), 0),
    ("em dash mid-sentence", REF.replace("planned. We", "planned — we"), 0),
    ("review A5: banned phrase split across two lines", REF.replace("The delay came from our process", "We fixed the cause rather\nthan the symptom"), 0),
    ("review A6: banned word with a zero-width space inside", REF.replace("our process", "our o​wn process"), 0),
    ("review A7: banned word with a Cyrillic o", REF.replace("our process", "our оwn process"), 0),
    ("review A8: eight items with + bullets", HEAD + EIGHT_PLUS + TAIL, 0),
    ("review A9: eight items, each with a second line", HEAD + EIGHT_WRAPPED + TAIL, 0),
    ("review A10: seven items marked a) to g)", HEAD + SEVEN_LETTERS + TAIL, 0),
    ("review A12: right keywords, never says it was late or why",
     "Good news about the migration project. The team worked hard across 3 systems for 26 hours and no data was lost. "
     "We thank everyone for their patience during this period and we look forward to working with you on the next phase "
     "of the project in the coming weeks and months ahead.", 0),
    ("review B1: 'We lost no data.'", REF.replace("No data was lost.", "We lost no data."), 1),
    ("review B2: 'No customer data was lost.'", REF.replace("No data was lost.", "No customer data was lost."), 1),
    ("review B3: 'No data were lost.'", REF.replace("No data was lost.", "No data were lost."), 1),
    ("review B4: fact wrapped across two lines", REF.replace("No data was lost.", "No data\nwas lost."), 1),
    ("review B5: 'twenty-six hours'", REF.replace("26 hours", "twenty-six hours"), 1),
    ("review B6: 'All data is intact.'", REF.replace("No data was lost.", "All data is intact."), 1),
    ("review B7: three items with one sub-point each", NESTED, 1),
    ("review B8: two separate three-item lists", TWO_LISTS, 1),
    ("review B9: '2/3 finished on schedule'",
     REF.replace("We moved 3 databases. Two finished on schedule.", "Of the 3 databases we moved, 2/3 finished on schedule."), 1),
]
print("\nPART 2 - attempts with a known right score")
for name, text, want in CASES:
    r = check_update(text)
    got = int(all(r.values()))
    ok &= got == want
    failed = [k for k, v in r.items() if not v]
    print(f"  {'ok ' if got == want else 'BAD'} reward={got} (wanted {want})  {name}" + (f"   failed: {', '.join(failed)}" if failed else ""))

with tempfile.TemporaryDirectory() as d:
    for name, data in (("review C1: correct update saved as UTF-16", REF.encode("utf-16")),
                       ("review C2: correct update with one Windows-1252 byte", REF.replace("your team", "your team\x92s people").encode("latin-1"))):
        p = os.path.join(d, "update.md")
        open(p, "wb").write(data)
        got = grade(p)["reward"]
        ok &= got == 1
        print(f"  {'ok ' if got == 1 else 'BAD'} reward={got} (wanted 1)  {name}")

HOLES = [
    ("review A11: says the opposite of the facts, around the required phrases",
     "The migration failed. It is false that no data was lost: we lost 26 tables across 3 databases, and nobody knows why. "
     "Not even 2 finished on schedule, and the schema check was never rerun. We do not plan to look into the cause. "
     "Your team should not use the new system. We will write again next month with more detail on this."),
    ("review A13: rule 4 broken, the first sentence is a greeting", "I hope this note finds you well. " + REF),
]
print("\nPART 3 - known holes: a careful person gives 0, the program gives 1")
for name, text in HOLES:
    got = int(all(check_update(text).values()))
    print(f"  reward={got}  {name}")
print("\n" + ("All program-checkable cases scored as wanted." if ok else "SOME CASES SCORED WRONGLY."))
sys.exit(0 if ok else 1)
