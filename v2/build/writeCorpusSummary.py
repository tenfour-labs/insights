"""Write the headline numbers of the warehouse as a Markdown file.

Run:  uv run python build/writeCorpusSummary.py
Output: ~/data/aiCorpus/warehouse/reports/corpusSummary.md  (counts only, no message text)
"""
import os

import duckdb

WH = os.path.expanduser("~/data/aiCorpus/warehouse")
OUT = os.path.join(WH, "reports/corpusSummary.md")
MESSAGES = "('prompt', 'queuedPrompt', 'attachmentOnly', 'promptOnlyInHistory', 'promptOnlyInDashboard', 'promptOnlyInAugustDb')"
DECISIONS = "('dialogAnswer', 'command', 'interrupt', 'toolRejection', 'permissionDecision', 'undo', 'feedback')"
NAMES = {"chatgpt": "ChatGPT (web, desktop, mobile, voice)", "claudeAi": "claude.ai chats", "claudeDesign": "Claude design chats",
         "claudeCode": "Claude Code (terminal, desktop Code tab, IDE)", "cowork": "Cowork (Claude desktop)",
         "claudeCodeCloud": "Claude Code cloud sessions", "claudeCodeHistory": "Claude Code typed-prompt history (no session log)",
         "codex": "Codex (terminal, desktop, IDE)", "codexHistory": "Codex typed-prompt history (no session log)",
         "codexDictation": "Codex dictation log (no session log)", "codexExtras": "Codex side stores (drafts, goals, pastes)",
         "hermes": "Hermes agent (desktop, Discord, Telegram, Slack)", "openclaw": "OpenClaw agent (voice)",
         "dsh": "DSH harness", "opencode": "OpenCode", "opencodeHistory": "OpenCode typed-prompt history",
         "omnigentHistory": "Omnigent typed-prompt history", "vmlx": "vmlx local chat",
         "tokenDashboard": "Claude Code prompts kept by a usage dashboard (no session log)",
         "gymLedger": "Claude Code sessions kept by the July database (no session log)",
         "cursor": "Cursor", "copilot": "VS Code Copilot", "grokCli": "Grok CLI", "geminiCli": "Gemini CLI",
         "savedTranscript": "Saved transcripts (Kimi, ChatGPT after April, voice)", "instructionFile": "Instruction files you wrote",
         "augustDb": "Prompts recovered from the August database (raw log gone)"}


def table(con, sql, header):
    rows = con.execute(sql).fetchall()
    out = ["| " + " | ".join(header) + " |", "|" + "---|" * len(header)]
    for r in rows:
        out.append("| " + " | ".join(f"{v:,}" if isinstance(v, int) else str(v if v is not None else "") for v in r) + " |")
    return out


def main():
    con = duckdb.connect(os.path.join(WH, "corpus.duckdb"), read_only=True)
    one = lambda q: con.execute(q).fetchall()[0][0]
    mine = "author = 'darrell' and is_canonical"
    lines = ["# Corpus summary", "",
             "Counts use rows judged as yours and counted once (`author = 'darrell' and is_canonical`).", "",
             f"- Events (every message, tool call, and tool result): {one('select count(*) from events'):,}",
             f"- Conversations: {one('select count(*) from sessions'):,} "
             f"({one('select count(*) from sessions where is_subagent'):,} of them run by subagents)",
             f"- Your messages: {one(f'select count(*) from human_messages where {mine} and signal in {MESSAGES}'):,}",
             f"- Your decisions (dialog answers, commands, interrupts, refusals, permissions, undos, ratings): "
             f"{one(f'select count(*) from human_messages where {mine} and signal in {DECISIONS}'):,}",
             f"- Standing instructions you wrote: {one(f'select count(*) from human_messages where {mine} and signal = $$standingInstruction$$'):,}",
             f"- Blank messages (no text and no attachment in the source), not counted above: "
             f"{one(f'select count(*) from human_messages where {mine} and signal = $$blank$$'):,}",
             f"- Prompts the rules could not decide (`unsure`): "
             f"{one('select count(*) from human_messages where author = $$unsure$$ and is_canonical and signal <> $$chosenDocument$$'):,}",
             f"- Files you uploaded to projects, author unknown: "
             f"{one('select count(*) from human_messages where signal = $$chosenDocument$$ and is_canonical'):,}",
             f"- First and last message: {one(f'select min(ts_utc)::date from human_messages where {mine}')} to "
             f"{one(f'select max(ts_utc)::date from human_messages where {mine}')}", "",
             "## By product", ""]
    rows = con.execute(f"""
        select product, min(ts_utc)::date, max(ts_utc)::date,
               count(distinct session_id) filter (where author = 'darrell' and signal in {MESSAGES}),
               count(*) filter (where author = 'darrell' and signal in {MESSAGES}),
               count(*) filter (where author = 'darrell' and signal in {DECISIONS}),
               count(*) filter (where author = 'unsure' and signal <> 'chosenDocument')
        from human_messages where is_canonical group by all order by 5 desc""").fetchall()
    lines += ["| Product | First day | Last day | Conversations with a message of yours | Your messages | Your decisions | Unsure |",
              "|---|---|---|---|---|---|---|"]
    for p, d0, d1, s, n, o, u in rows:
        lines.append(f"| {NAMES.get(p, p)} | {d0 or ''} | {d1 or ''} | {s:,} | {n:,} | {o:,} | {u:,} |")
    lines += ["", "## By year", ""]
    lines += table(con, f"""
        select coalesce(year(ts_utc)::varchar, 'no date'), count(*), sum(chars)::bigint,
               count(*) filter (where modality = 'voice'), count(distinct product)
        from human_messages where {mine} and signal in {MESSAGES} group by all order by 1""",
        ["Year", "Your messages", "Characters", "Spoken", "Products used"])
    lines += ["", "## By kind of signal", ""]
    lines += table(con, f"select signal, count(*) from human_messages where {mine} group by all order by 2 desc",
                   ["Signal", "Counted once"])
    lines += ["", "## Copies found (kept in `human_messages`, never counted)", ""]
    lines += table(con, "select copy_of, count(*) from human_messages where copy_of is not null group by all order by 2 desc",
                   ["Kind of copy", "Rows"])
    lines += ["", "## Prompts the rules could not decide, by rule", ""]
    lines += table(con, """select rule, count(*) from human_messages where author = 'unsure' and is_canonical
                           and signal <> 'chosenDocument' group by all order by 2 desc""", ["Rule", "Rows"])
    lines += ["", "## What the rules set aside (stays in `events`, not counted as yours)", ""]
    lines += table(con, """select d.rule, count(*) from human_decisions d where d.author = 'notDarrell'
                           group by all order by 2 desc limit 20""", ["Rule", "Events"])
    open(OUT, "w").write("\n".join(lines) + "\n")
    print(f"wrote {OUT}")
    print("\n".join(lines))


if __name__ == "__main__":
    main()
