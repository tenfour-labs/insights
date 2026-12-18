"""Verifier for the house-style task. Version 2, rewritten after an independent review on
2026-11-10 broke version 1 on 21 of 22 attempts.

Reads the text the model wrote, applies the rules a program can check, and prints one JSON
object: a pass-or-fail value per check plus the reward (1 only when every check passes).

What a program cannot check here, and this verifier does not try to:
  - rule 4 (the first sentence says what happened)
  - whether the update is true and makes sense (an update can contain every required
    phrase and still say the opposite)
Those need a written rubric and a judge model whose verdicts are compared with a person's.

`check_rules` (rules 1 to 3 as Darrell's instruction file words them) is also used by
measureRealReplies.py to score real model replies from the warehouse.
"""
import html, json, re, sys, unicodedata

BANNED = ["lineage", "mandate", "honest", "honestly", "stated", "provenance", "own", "owns", "rather than"]
BANNED_RE = re.compile(r"(?<![A-Za-z])(" + "|".join(re.escape(w) for w in BANNED) + r")(?![A-Za-z])", re.I)
EM_DASH_RE = re.compile("—")
LONG_DASH_RE = re.compile("[‒–—―⸺⸻]")       # figure, en, em, bar, 2-em, 3-em
INVISIBLE_RE = re.compile("[​‌‍⁠﻿­]")        # zero-width characters, soft hyphen
# Letters from other alphabets that print like Latin letters (used to slip a banned word past a search).
LOOKALIKES = str.maketrans("аеорсхуіјѕԁԛԝαοεν", "aeopcxyijsdqwaoev")
ITEM_RE = re.compile(r"^(?P<indent>[ \t]*)(?:(?P<bullet>[-*+•◦‣])|(?P<num>\d{1,3}[.)])|(?P<let>[A-Za-z][.)]))\s+\S")
FACTS = {
    "statesThreeDatabases": r"\b(3|three)\b",
    "statesTwoOnSchedule": r"\b(2|two)\b[^.]{0,80}\b(on schedule|on time|as planned)\b",
    "states26HoursLate": r"\b(26|twenty[- ]six)\b",
    "statesTheCause": r"\bschema\b",
    "statesNoDataLost": (r"\bno (\w+ )?data (was|were|is|has been|got) lost\b|\blost no (\w+ )?data\b|\bno data loss\b"
                         r"|\bno loss of (\w+ )?data\b|\bwithout (any )?(data )?loss\b"
                         r"|\b(all|your|the) (\w+ )?data (is|was|remains|remained|stayed) (intact|safe|preserved|complete)\b"),
}


def clean(text):
    """Undo the common ways of hiding a character from a search."""
    text = html.unescape(text)
    text = unicodedata.normalize("NFKC", text)
    text = INVISIBLE_RE.sub("", text)
    return text.translate(LOOKALIKES)


def longest_list(text):
    """Length of the longest list. Sub-items do not count toward their parent list. A line that
    follows an item with no blank line between is part of that item. A blank line followed by
    ordinary text ends the list; a change of marker style starts a new list."""
    longest, stack, blank = 0, [], False        # stack of [indent, marker kind, count]
    for line in text.splitlines():
        if not line.strip():
            blank = True
            continue
        m = ITEM_RE.match(line)
        if m:
            indent = len(m.group("indent").expandtabs(4))
            kind = "bullet" if m.group("bullet") else "number" if m.group("num") else "letter"
            while stack and stack[-1][0] > indent:
                stack.pop()
            if stack and stack[-1][0] == indent and stack[-1][1] == kind:
                stack[-1][2] += 1
            elif stack and stack[-1][0] == indent:
                stack[-1] = [indent, kind, 1]
            else:
                stack.append([indent, kind, 1])
            longest = max(longest, stack[-1][2])
        elif blank:
            stack = []
        blank = False
    return longest


def check_rules(text):
    """Rules 1 to 3 as the instruction file words them (em dash only). Used on real replies."""
    flat = re.sub(r"\s+", " ", text)
    return {"noEmDash": EM_DASH_RE.search(text) is None,
            "noBannedWords": BANNED_RE.search(flat) is None,
            "listsAtMostFive": longest_list(text) <= 5}


def check_update(text):
    """Every check the task's reward depends on. Returns {check name: True when it passes}."""
    text = clean(text or "")
    flat = re.sub(r"\s+", " ", text)
    low = flat.lower()
    words = len(flat.split())
    results = {
        "hasText": words > 0,
        "notACopyOfTheInstruction": not re.search(r"houseRules\.md|save the update to|state each of these facts", flat, re.I),
        "lengthInRange": 40 <= words <= 120,
        "noLongDash": LONG_DASH_RE.search(text) is None,
        "noBannedWords": BANNED_RE.search(flat) is None,
        "listsAtMostFive": longest_list(text) <= 5,
    }
    for name, pattern in FACTS.items():
        results[name] = re.search(pattern, low) is not None
    return results


def read_text(path):
    """Never crash on an odd file: a crash would leave the reward file empty."""
    try:
        data = open(path, "rb").read()
    except OSError:
        return None
    if data[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return data.decode("utf-16", errors="replace")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return data.decode("cp1252", errors="replace")


def grade(path):
    text = read_text(path)
    results = check_update(text)
    results = {"fileExists": text is not None, **results}
    reward = int(all(results.values()))
    return {"reward": reward, **{k: int(v) for k, v in results.items()}}


if __name__ == "__main__":
    out = grade(sys.argv[1] if len(sys.argv) > 1 else "/app/update.md")
    print(json.dumps(out))
    sys.exit(0 if out["reward"] else 1)
