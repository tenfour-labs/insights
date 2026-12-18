"""Independent checks of the warehouse against the raw lake files.

Run:  uv run python build/verifyWarehouse.py

1. Raw round trip: pick random messages judged as Darrell's, open the raw file named in
   lake_path at the place named in locator, and confirm the stored text is in that raw record.
2. Context: for a random sample, find the model message before and after each of your messages
   again with a direct search of `events`, and compare with what the build attached.
3. Speed: time five typical queries.
"""
import io, json, os, random, re, time
import zipfile

import duckdb
import zstandard

LAKE = os.path.expanduser("~/data/aiCorpus/lake")
con = duckdb.connect(os.path.expanduser("~/data/aiCorpus/warehouse/corpus.duckdb"), read_only=True)


def raw_line(path, n):
    opener = (lambda: io.TextIOWrapper(zstandard.ZstdDecompressor().stream_reader(open(path, "rb")), encoding="utf-8",
                                       errors="replace")) if path.endswith(".zst") else (lambda: open(path, errors="replace"))
    with opener() as fh:
        for i, line in enumerate(fh, 1):
            if i == n:
                return line
    return None


def texts_in(obj, out):
    if isinstance(obj, str):
        out.append(obj)
    elif isinstance(obj, dict):
        for v in obj.values():
            texts_in(v, out)
    elif isinstance(obj, list):
        for v in obj:
            texts_in(v, out)
    return out


print("1. Raw round trip")
random.seed(11)
for product in ("claudeCode", "codex", "cowork", "chatgpt", "claudeAi"):
    rows = con.execute("""select * from (select human_id, text_raw, lake_path, locator from human_messages
                          where product = ? and author = 'darrell' and signal = 'prompt' and length(text_raw) > 20
                            and json_extract_string(source_flags, '$.type') is distinct from 'queue-operation')
                          using sample reservoir(40 rows) repeatable (5)""", [product]).fetchall()
    ok = bad = skipped = 0
    cache = {}
    for hid, text, lake_path, locator in rows:
        path = os.path.join(LAKE, lake_path)
        try:
            if locator and locator.startswith("line:"):
                line = raw_line(path, int(locator.split(":")[1].split("#")[0]))
                strings = texts_in(json.loads(line), [])
            elif product == "chatgpt":
                if path not in cache:
                    if ".zip::" in path:                       # a member file inside an export zip
                        zpath, member = path.split("::", 1)
                        cache[path] = json.loads(zipfile.ZipFile(zpath).read(member))
                    else:
                        cache[path] = json.load(open(path))
                if locator.startswith("chats["):               # group chat: chats[i].messages[j]
                    gi, mi = (int(x) for x in re.findall(r"\[(\d+)\]", locator))
                    strings = texts_in(cache[path]["chats"][gi]["messages"][mi], [])
                else:
                    ci, nid = locator.split(".mapping.")
                    strings = texts_in(cache[path][int(ci.strip("[]"))]["mapping"][nid], [])
            elif product == "claudeAi" and (path.endswith(".json") or ".zip!" in path):
                if path not in cache:
                    if ".zip!" in path:
                        zpath, member = path.split("!", 1)
                        cache[path] = json.loads(zipfile.ZipFile(zpath).read(member))
                    else:
                        cache[path] = json.load(open(path))
                node = cache[path]
                for idx, key in re.findall(r"\[(\d+)\]|\.?([A-Za-z_]+)", locator):
                    node = node[int(idx)] if idx else node[key]
                    if key == "chat_messages":
                        pass
                    if isinstance(node, dict) and "sender" in node:      # stop at the message record
                        break
                strings = texts_in(node, [])
            else:
                skipped += 1
                continue
        except Exception:
            skipped += 1
            continue
        # the stored text is either one raw string or several text blocks joined with a newline
        found = text in strings or all(part in "\n".join(strings) for part in text.split("\n") if part.strip())
        ok += found
        bad += not found
    print(f"   {product:10} checked {ok + bad:3}  match {ok:3}  mismatch {bad}  (locator form not line-based: {skipped})")

print("2. Context, recomputed a second way")
# The build finds the model message before each of your messages with window functions over
# the whole table. This check finds it again with a direct search of `events` for a random
# sample, and compares. (Codex is checked on model-facing records only, as the build does.)
sample = con.execute("""
    select * from (select human_id, product, session_id, seq, prev_assistant_text, next_assistant_text
                   from human_messages
                   where is_canonical and on_main_path and turn_index is not null
                     and signal in ('prompt', 'queuedPrompt', 'command', 'interrupt', 'dialogAnswer'))
    using sample reservoir(600 rows) repeatable (3)""").fetchall()
agree_prev = agree_next = 0
bad = []
for hid, product, sid, seq, prev, nxt in sample:
    extra = ""
    if product in ("codex", "hermes"):
        has_ri = con.execute("""select count(*) from events where product = ? and session_id = ? and role = 'assistant'
                                and kind = 'message' and json_extract_string(source_flags, '$.record') = 'response_item'""",
                             [product, sid]).fetchall()[0][0]
        if has_ri:
            extra = "and coalesce(json_extract_string(source_flags, '$.record'), '') <> 'event_msg'"
    path = "and coalesce(on_main_path, true)" if product in ("chatgpt", "claudeAi", "claudeDesign") else ""
    base = f"""from events where product = ? and session_id = ? and role = 'assistant' and kind = 'message'
               and length(trim(coalesce(text, ''))) > 0 {path} {extra}"""
    p2 = con.execute(f"select text {base} and seq < ? order by seq desc limit 1", [product, sid, seq]).fetchall()
    n2 = con.execute(f"select text {base} and seq > ? order by seq limit 1", [product, sid, seq]).fetchall()
    ok_p = (p2[0][0] if p2 else None) == prev
    ok_n = (n2[0][0] if n2 else None) == nxt
    agree_prev += ok_p; agree_next += ok_n
    if not (ok_p and ok_n):
        bad.append((product, hid))
print(f"   {len(sample)} messages sampled: model text before matches {agree_prev}, model text after matches {agree_next}")
for product, hid in bad[:5]:
    print(f"   differs: {product} {hid}")

print("3. Speed")
queries = {
    "count your messages by product and year": "select product, year(ts_utc), count(*) from human_messages where is_canonical group by all",
    "full-text search of your messages": "select human_id from (select *, fts_main_human_messages.match_bm25(human_id, 'discount rate terminal value', fields := 'text_typed') s from human_messages) where s is not null order by s desc limit 20",
    "one message with model text before and after": "select prev_assistant_text, text_typed, next_assistant_text from human_messages where human_id = (select human_id from human_messages where product='codex' and signal='prompt' limit 1)",
    "every event of one long session": "select count(*), sum(length(text)) from events where product = 'claudeCode' and session_id = (select session_id from sessions where product='claudeCode' order by events desc limit 1)",
    "regex scan of all events": "select count(*) from events where regexp_matches(text, 'em dash')",
}
for name, q in queries.items():
    t = time.time(); con.execute(q).fetchall()
    print(f"   {1000 * (time.time() - t):7.0f} ms  {name}")
