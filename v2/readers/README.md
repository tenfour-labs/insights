# Reader contract

A reader turns one product's raw files into rows of the `events` table. Read
`common.py` first (column list with meanings, `EventWriter`, `eid`, `to_ts`, `js`,
`lake_rel`) and `chatgptExport.py` (a finished reader to copy the pattern from).

Read completed snapshots from `~/data/aiCorpus/lake/raw/<snapshot>/`. Each snapshot has a checksum list at `~/data/aiCorpus/lake/manifest/files<snapshot>.jsonl`.

From the repository root, run `bash v2/bin/dailyCapture.sh` to capture the local sources. Run `cd v2 && .venv/bin/python bin/refreshWarehouse.py` to read available sources and build DuckDB. Add `--skip-build` to write only Parquet files.

Use the Python standard library, pyarrow, duckdb, and zstandard.

## Rules

1. Keep everything. Every record in a raw session becomes at least one event,
   including hidden, system, meta, and unknown record types (unknown types get
   `kind="meta"` and the raw record in `content_json`). Count unknown types and
   report them.
2. Never edit text. `text` holds the content exactly as the source stores it:
   no trimming, no stripping of tags such as `<system-reminder>`, no case or
   whitespace changes. Readers do not decide whether a person typed something.
   That decision is made later, in one place, from the columns you fill.
3. `role` is the source's own label (user, assistant, tool, system; `meta` for
   records with no role). `kind` says what the event is:
   `message`, `thinking`, `tool_call`, `tool_result`, `context_injection`,
   `system_prompt`, `interrupt`, `compaction_summary`, `feedback`, `meta`.
   A user-role record that holds only tool results is `role="user", kind="tool_result"`.
4. One event per content block kind. If one raw record holds text plus tool
   calls plus thinking, emit separate events in order (locator `line:N#blockIndex`).
   Text blocks of the same user message are joined with one `\n` into a single
   `message` event; images and files go to `attachments`.
5. `text` is the most readable form: message text; for `tool_call` the tool
   name, a newline, then the input as JSON; for `tool_result` the result text.
   Put the original structured block in `content_json` whenever it is more than
   plain text.
6. `source_flags` is a small JSON object of flags the source itself set, copied
   by name (for example `isMeta`, `isSidechain`, `isCompactSummary`, `userType`,
   `permissionMode`, `originator`, `thread_source`, tool name as `tool`). These
   flags are what the later human-or-not rules use, so copy every flag that hints
   at who or what produced the record.
7. Each session starts with one event `seq=0, role="meta", kind="meta"` whose
   `content_json` holds session-level facts (start folder, version, title,
   originator, parent ids). `seq` then counts up in file order.
8. Sessions driven by another agent (subagents, sidechains, child threads) get
   `is_subagent=true` and `parent_session_id` when the source gives it.
9. Copies. The lake holds the same session in several snapshots (live Mac,
   August backups, staging folders). Emit each session once: pick the copy with
   the most records. Check whether shorter copies are prefixes of the winner and
   report how many are not. Write the choice list to
   `~/data/aiCorpus/warehouse/reports/<reader>Copies.json`
   (session id -> candidate lake paths, record counts, chosen path).
10. Replays. If a message with the same native id and same text appears in more
    than one session (resume or fork copies history into a new file), keep all
    of them and add `"replayed": true` to `source_flags` on every copy except the
    one in the earliest-starting session.
11. `event_id = eid(product, session_id, native id or line number)`; it must be
    unique within your product.
12. Timestamps go through `to_ts` (UTC). `lake_path = lake_rel(path)`.

## Before you report back

Run these checks and include the numbers:
- sessions, events by role and kind, first and last timestamp;
- zero duplicate `event_id`;
- an independent count of user-role records in the winning raw files that equals
  the count of user-role events you wrote (explain any gap);
- for 3 sessions picked at random, rebuild the user message texts from Parquet
  and confirm they equal the raw text byte for byte.

## Boundaries

Edit only your reader in `v2/readers/`. Write its output to
`warehouse/events/product=<yours>/` and `warehouse/reports/`. Report any
changes you need in `common.py`. Leave other readers and their output files
alone. Keep the final report under 400 words. Include counts and structure.
Omit personal message content.
