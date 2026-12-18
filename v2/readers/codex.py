"""OpenAI Codex (CLI, desktop app, IDE extension) -> events.

Sources in the lake:
  * rollout logs `rollout-<timestamp>-<uuid>.jsonl[.zst]`, one file per session       -> product "codex"
  * typed-prompt history `history.jsonl` / `codexHistory.jsonl`, one line per prompt  -> product "codexHistory"
  * the desktop app databases macLive/codexState.sqlite (thread names, parent-child links) and
    macLive/codexThreadHistory.sqlite. The thread history database is a projection of the rollout
    files (every item id in it exists in a rollout), so it is used as a cross-check, not as a source.

Rollout format. Each line is {timestamp, type, payload} (newer lines add `ordinal` and `metadata`).
`type` is session_meta, turn_context, response_item, event_msg, compacted, world_state,
token_usage_record, inter_agent_communication_metadata, realtime_item, retained_context.
Two generations of the format exist. Codex 0.14x rewrote old files into "paginated" mode: it added
`ordinal`, turned the old event_msg records (user_message, agent_message, exec_command_end, ...) into
event_msg/item_completed records, and left out some records (rolled-back turns, `compacted` records,
history a forked thread had copied from its parent). The August snapshots still hold the old form.

Three more facts shape the output:
  * Sessions whose session_meta originator is "hermes" are skipped. The Hermes reader emits them.
  * The desktop app can import sessions from other agents (Claude Code). It lists them in the state
    database and gives their turns ids that start with "external-import-turn-". Events of such turns
    get `imported_turn` in source_flags, and every event of the session gets `session_imported_from`.
  * content_json preserves raw opaque encrypted_content verbatim at 100% byte fidelity (INV-06)
    and leaves out base64 file data (a note with the length replaces each base64 blob).
    `text` is copied unchanged, whatever its size.

Run order (main):
  1. scan every rollout copy in a process pool (record counts, digests, session facts);
  2. pick one copy per session, write reports/codexCopies.json;
  3. find records a forked thread copied from its parent (contract rule 10);
  4. write events for the chosen copies in a process pool, then the prompt history;
  5. cross-check against the thread history database, write reports/codexRun.json.
"""
import array, collections, hashlib, io, json, os, re, sqlite3, sys, time
from multiprocessing import Pool

import zstandard

from common import (
    EVENTS_DIR, LAKE_RAW, RAW, ROOT, EventWriter, commit_product_batches, eid, js,
    lake_rel, latest_snapshot_path, rel_in_snapshot, snapshot_of, snapshot_paths,
    snapshot_roots, to_ts,
)

REPORTS = os.path.join(ROOT, "warehouse/reports")
ROLLOUT_RX = re.compile(r"^rollout-.*\.jsonl(\.zst)?$")
UUID_RX = re.compile(r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\.jsonl")
WORKERS = max(2, min(14, (os.cpu_count() or 4) - 2))

# Folder -> host. First match wins. The order also breaks ties between copies (earlier = preferred).
HOST_RULES = [
    ("macLive/", "mac"),
    ("fgBackstage/", "fgBackstage"),
    ("gathered/claudeHistoryReview/fgBackstage/codex/", "fgBackstage"),
    ("gathered/claudeHistoryReview/macPreReset20260819/", "mac"),
    ("augustStaging/corpusStaging/3080/", "fgBackstage"),
    ("gathered/claudeHistoryReview/fgBackstage/", "fgBackstage"),
    ("augustStaging/corpusStaging/x10/wsl-home-20260415/", "wsl"),
]
HISTORY_FILES = [  # (path under RAW, host)
    ("macLive/codexHistory.jsonl", "mac"),
    ("fgBackstage/codexHistory.jsonl", "fgBackstage"),
    ("gathered/claudeHistoryReview/macPreReset20260819/.codex/history.jsonl", "mac"),
    ("gathered/claudeHistoryReview/fgBackstage/codex/history.jsonl", "fgBackstage"),
    ("augustStaging/corpusStaging/x10/wsl-home-20260415/.codex/history.jsonl", "wsl"),
]
STATE_DB = latest_snapshot_path("macLive/codexState.sqlite") or os.path.join(RAW, "macLive/codexState.sqlite")
THREAD_DB = latest_snapshot_path("macLive/codexThreadHistory.sqlite") or os.path.join(RAW, "macLive/codexThreadHistory.sqlite")

SESSION_FLAG_KEYS = ("originator", "thread_source", "forked_from_id", "parent_thread_id", "cli_version",
                     "model_provider")
IMPORT_TURN_PREFIX = "external-import-turn-"
DESKTOP_ORIGINATORS = {"Codex Desktop", "codex_work_desktop"}
CLI_ORIGINATORS = {"codex-tui", "codex_cli_rs", "codex_exec"}

# Record shapes this reader maps on purpose. Anything else becomes kind="meta" with the raw record
# in content_json and is counted in the run report as unknown.
KNOWN_TOP = {"session_meta", "turn_context", "response_item", "event_msg", "compacted", "world_state",
             "token_usage_record", "inter_agent_communication_metadata", "realtime_item", "retained_context"}
KNOWN_RESPONSE = {"message", "reasoning", "function_call", "function_call_output", "custom_tool_call",
                  "custom_tool_call_output", "local_shell_call", "web_search_call", "tool_search_call",
                  "tool_search_output", "image_generation_call", "agent_message", "additional_tools",
                  "configuration_update"}
KNOWN_EVENT = {"user_message", "agent_message", "agent_reasoning", "item_completed", "turn_aborted",
               "token_count", "task_started", "task_complete", "thread_settings_applied",
               "thread_goal_updated", "sub_agent_activity", "guardian_assessment", "context_compacted",
               "thread_name_updated", "thread_rolled_back", "exec_command_end", "patch_apply_end",
               "mcp_tool_call_end", "web_search_end", "view_image_tool_call", "image_generation_end",
               "collab_waiting_end", "collab_agent_spawn_end", "collab_close_end",
               "collab_agent_interaction_end", "dynamic_tool_call_request", "dynamic_tool_call_response",
               "error", "entered_review_mode", "exited_review_mode"}
KNOWN_ITEM = {"UserMessage", "AgentMessage", "Reasoning", "CommandExecution", "FileChange", "McpToolCall",
              "SubAgentActivity", "ImageView", "WebSearch", "Extension", "CollabAgentToolCall",
              "ContextCompaction", "FunctionCallOutput", "Plan", "HookPrompt", "DynamicToolCall",
              "EnteredReviewMode", "ExitedReviewMode"}
KNOWN_REALTIME = {"transcript_segment", "bem_item_promoted", "realtime_session_started",
                  "realtime_session_closed"}


# ----------------------------------------------------------------------------- small helpers

def lines_of(path):
    """Yield raw lines of a .jsonl or .jsonl.zst file without loading it whole."""
    if path.endswith(".zst"):
        with open(path, "rb") as f:
            yield from io.BufferedReader(zstandard.ZstdDecompressor().stream_reader(f, read_size=1 << 20), 1 << 20)
    else:
        with open(path, "rb") as f:
            yield from f


def _lake_abs(rel):
    """Resolve either a lake-relative path (`raw/<snap>/...`) or legacy RAW-relative path."""
    if os.path.isabs(rel):
        return rel
    if rel.startswith("raw/"):
        return os.path.join(ROOT, "lake", rel)
    return os.path.join(RAW, rel)


def _snap_desc(rel):
    return tuple(-ord(ch) for ch in snapshot_of(rel))


def host_of(rel):
    inner = rel_in_snapshot(rel)
    for i, (prefix, host) in enumerate(HOST_RULES):
        if inner.startswith(prefix):
            return host, i
    return None, len(HOST_RULES)


def find_rollouts():
    out = []
    roots = [(os.path.basename(RAW), RAW)] if os.environ.get("AICORPUS_SNAPSHOT_ONLY") == "1" else snapshot_roots()
    for _, base in roots:
        if not os.path.isdir(base):
            continue
        for d, _, files in os.walk(base):
            for f in files:
                if ROLLOUT_RX.match(f):
                    out.append(lake_rel(os.path.join(d, f)))
    return sorted(out)


def _norm(v):
    """Drop nulls and `metadata` so the old and the rewritten form of one record compare equal."""
    if isinstance(v, dict):
        return {k: _norm(x) for k, x in v.items() if x is not None and k != "metadata"}
    if isinstance(v, list):
        return [_norm(x) for x in v]
    return v


def _dig(obj):
    return hashlib.blake2b(json.dumps(obj, sort_keys=True, ensure_ascii=False).encode("utf-8", "surrogatepass"),
                           digest_size=8).digest()


def _epoch(ts):
    d = to_ts(ts)
    return d.timestamp() if d else float("nan")


def source_label(src):
    """session_meta.source as a short string: cli, vscode, exec, subagent:thread_spawn, subagent:other:guardian."""
    if isinstance(src, dict):
        sub = src.get("subagent")
        if isinstance(sub, dict):
            k = next(iter(sub), "")
            v = sub.get(k)
            return f"subagent:{k}" + (f":{v}" if isinstance(v, str) else "")
        if "subagent" in src:
            return f"subagent:{sub}"
        return json.dumps(src, sort_keys=True)[:80]
    return src


def spawn_parent(src):
    if isinstance(src, dict) and isinstance(src.get("subagent"), dict):
        ts = src["subagent"].get("thread_spawn")
        if isinstance(ts, dict):
            return ts.get("parent_thread_id")
    return None


def is_user_record(rtype, pl):
    """True for the four record shapes that carry a user-role entry."""
    if not isinstance(pl, dict):
        return False
    pt = pl.get("type")
    if rtype == "response_item":
        return pt == "message" and pl.get("role") == "user"
    if rtype == "event_msg":
        return pt == "user_message" or (pt == "item_completed" and (pl.get("item") or {}).get("type") == "UserMessage")
    if rtype == "realtime_item":
        return pl.get("role") == "user"
    return False


def native_id_of(rtype, pl):
    """The id the source gave a record, when it gives one."""
    if not isinstance(pl, dict):
        return None
    if rtype == "response_item":
        return pl.get("call_id") or pl.get("id")
    if rtype == "event_msg":
        if pl.get("type") == "item_completed":
            return (pl.get("item") or {}).get("id")
        return pl.get("call_id") or pl.get("callId") or pl.get("id")
    if rtype == "realtime_item":
        return pl.get("id")
    return None


def user_texts(rtype, pl):
    """Text blocks of a user-role record, in stored order."""
    pt = pl.get("type")
    if rtype == "response_item":
        return [b.get("text") or "" for b in pl.get("content") or [] if isinstance(b, dict) and b.get("type") == "input_text"]
    if rtype == "event_msg" and pt == "user_message":
        return [pl.get("message") or ""]
    if rtype == "event_msg":
        return [b.get("text") or "" for b in (pl.get("item") or {}).get("content") or [] if isinstance(b, dict) and b.get("type") == "text"]
    return [pl.get("text") or ""]


# ----------------------------------------------------------------------------- pass 1: scan a copy

def scan_copy(rel):
    """Read one rollout copy once. Return counts, digests, session facts. No events are written here."""
    path = _lake_abs(rel)
    line_d, ri_d, rec_d = bytearray(), bytearray(), bytearray()
    rec_ts = array.array("d")
    is_ri = bytearray()                  # 1 per record that is a response_item
    has_id = bytearray()                 # 1 per record that carries an id the model service or app assigned
    item_ids, user_text_d = set(), set() # for the cross-check against the thread history database
    ri_reasoning_digests = {}            # native_id -> digest of joined text on response_item/reasoning
    user_recs = []                       # per user-role record: digests of its text blocks
    user_main = []                       # per user-role record: (record index, digest of its longest text block)
    n = nbytes = bad = 0
    meta0, foreign, tsset = None, [], set()
    first_ts = last_ts = None
    thread_name = first_model = None
    external_import = False              # the app marks turns it imported from another agent with this turn id prefix
    # rolled-back turns: segments start at event_msg/task_started
    segs, off_ranges, rollbacks, rollbacks_unhandled = [], [], 0, 0   # seg = [start_idx, has_user_event, off]
    err = None
    try:
        for raw in lines_of(path):
            nbytes += len(raw)
            s = raw.rstrip(b"\r\n")
            if not s.strip():
                continue
            idx = n
            n += 1
            line_d += hashlib.blake2b(s, digest_size=8).digest()
            try:
                r = json.loads(s)
            except ValueError:
                bad += 1
                rec_d += b"\0" * 8; rec_ts.append(float("nan")); is_ri.append(0); has_id.append(0)
                continue
            if not isinstance(r, dict):
                rec_d += b"\0" * 8; rec_ts.append(float("nan")); is_ri.append(0); has_id.append(0)
                continue
            rtype, pl, ts = r.get("type"), r.get("payload"), r.get("timestamp")
            if ts:
                first_ts = first_ts or ts
                last_ts = ts
                tsset.add(ts)
            d = _dig([rtype, _norm(pl)])
            rec_d += d
            rec_ts.append(_epoch(ts))
            is_ri.append(1 if rtype == "response_item" else 0)
            if rtype == "response_item":
                ri_d += d
            nid = native_id_of(rtype, pl)
            has_id.append(1 if nid else 0)
            if is_user_record(rtype, pl):
                texts = user_texts(rtype, pl)
                ds = tuple(_dig(t) for t in texts)
                user_text_d.update(ds)
                user_recs.append(ds)
                if texts:
                    user_main.append((idx, ds[max(range(len(texts)), key=lambda k: len(texts[k]))]))
            if not isinstance(pl, dict):
                continue
            pt = pl.get("type")
            if rtype == "response_item" and pt == "reasoning" and nid:
                r_sum = pl.get("summary") or []
                r_texts = [b.get("text") or "" for b in r_sum if isinstance(b, dict) and isinstance(b.get("text"), str)]
                r_content = pl.get("content")
                if isinstance(r_content, list):
                    r_texts += [b.get("text") or "" for b in r_content if isinstance(b, dict) and isinstance(b.get("text"), str)]
                ri_reasoning_digests[nid] = _dig(_join(r_texts) or "")
            if nid and rtype in ("event_msg", "realtime_item"):
                item_ids.add(_dig(nid))
            if rtype == "session_meta":
                if meta0 is None:
                    meta0 = {k: v for k, v in pl.items() if k not in ("base_instructions", "dynamic_tools")}
                elif pl.get("id") and pl.get("id") != meta0.get("id") and pl["id"] not in foreign:
                    foreign.append(pl["id"])
            elif rtype == "turn_context":
                first_model = first_model or pl.get("model")
            elif rtype == "event_msg":
                if pt == "task_started":
                    segs.append([idx, False, False])
                    if str(pl.get("turn_id") or "").startswith(IMPORT_TURN_PREFIX):
                        external_import = True
                elif pt == "user_message" or (pt == "item_completed" and (pl.get("item") or {}).get("type") == "UserMessage"):
                    if segs:
                        segs[-1][1] = True
                elif pt == "thread_rolled_back":
                    rollbacks += 1
                    left = pl.get("num_turns") or 0
                    if not segs or not isinstance(left, int):
                        rollbacks_unhandled += 1
                    else:
                        end = idx                       # this marker stays on the main path
                        for seg in reversed(segs):
                            if left <= 0:
                                break
                            if not seg[2]:
                                seg[2] = True
                                off_ranges.append((seg[0], end))
                                if seg[1]:
                                    left -= 1
                            end = seg[0]
                        if left > 0:
                            rollbacks_unhandled += 1
                elif pt == "thread_name_updated" and pl.get("thread_name"):
                    thread_name = pl["thread_name"]
    except Exception as e:                                # unreadable file: report it, keep going
        err = repr(e)
    m = UUID_RX.search(os.path.basename(rel))
    return {
        "rel": rel, "sid": (meta0 or {}).get("id") or (m.group(1) if m else None),
        "n": n, "bytes": nbytes, "bad": bad, "first_ts": first_ts, "last_ts": last_ts,
        "distinct_ts": len(tsset), "meta0": meta0 or {}, "foreign": foreign, "thread_name": thread_name,
        "first_model": first_model, "external_import": external_import,
        "off_ranges": off_ranges, "rollbacks": rollbacks, "rollbacks_unhandled": rollbacks_unhandled, "err": err,
        "line_d": bytes(line_d), "ri_d": bytes(ri_d), "rec_d": bytes(rec_d), "rec_ts": rec_ts.tobytes(), "is_ri": bytes(is_ri),
        "has_id": bytes(has_id), "item_ids": item_ids, "user_text_d": user_text_d, "user_recs": user_recs,
        "user_main": user_main, "ri_reasoning_digests": ri_reasoning_digests,
    }


# ----------------------------------------------------------------------------- pass 2: choose copies

def _chunks8(b):
    return [b[i:i + 8] for i in range(0, len(b), 8)]


def rank_copy(c):
    """Most records first. Ties: more distinct timestamps (some rewritten copies carry one timestamp
    on every record), then more bytes, then the folder order in HOST_RULES, then newest snapshot."""
    return (-c["n"], -c["distinct_ts"], -c["bytes"], host_of(c["rel"])[1], _snap_desc(c["rel"]), c["rel"])


def relation(winner, other):
    """How a copy that was not chosen relates to the chosen one."""
    if other["line_d"] == winner["line_d"]:
        return "identical"
    if winner["line_d"].startswith(other["line_d"]):
        return "prefix"
    # The two format generations never match byte for byte, so compare the conversation records
    # (response_item payloads, nulls and `metadata` removed) in order.
    if other["ri_d"] == winner["ri_d"]:
        return "conversation_equal"
    if winner["ri_d"].startswith(other["ri_d"]):
        return "conversation_prefix"
    if set(_chunks8(other["ri_d"])) <= set(_chunks8(winner["ri_d"])):
        return "conversation_subset"          # every conversation record is in the chosen copy, but not as a prefix
    return "not_prefix"


def choose_copies(scans):
    by = collections.defaultdict(list)
    for c in scans:
        by[c["sid"]].append(c)
    hermes = {sid for sid, cs in by.items()
              if any(str(c["meta0"].get("originator") or "").lower() == "hermes" for c in cs)}
    winners, report = {}, {}
    for sid, cs in by.items():
        if sid in hermes:
            continue
        cs.sort(key=rank_copy)
        w = cs[0]
        winners[sid] = w
        cands = []
        for c in cs:
            rel = "chosen" if c is w else relation(w, c)
            missing_user = 0                 # user-role records with no text block that the chosen copy also holds
            if c is not w:
                missing_user = sum(1 for ds in c["user_recs"] if ds and not any(d in w["user_text_d"] for d in ds))
            cands.append({"path": lake_rel(_lake_abs(c["rel"])), "records": c["n"], "bytes": c["bytes"],
                          "format": c["meta0"].get("history_mode") or "legacy", "last_ts": c["last_ts"],
                          "relation": rel, "user_records_not_in_chosen": missing_user})
        report[sid] = {"chosen": lake_rel(_lake_abs(w["rel"])), "candidates": cands}
    return by, winners, report, hermes


# ----------------------------------------------------------------------------- pass 3: replays

REPLAY_WINDOW_S = 10.0    # a fork writes the copied history within a few seconds of creating the file
SOURCE_SLACK_S = 2.0


def session_start(c):
    t = _epoch(c["meta0"].get("timestamp"))
    return t if t == t else _epoch(c["first_ts"])


def find_replays(by, winners):
    """Mark records that a session copied from an earlier session (contract rule 10).

    Most Codex records carry no id, and a fork stamps the copied records with the time of the fork,
    so three tests are used:

    A. Copied history at the head of a fork. A session has source sessions when its session_meta
       names `forked_from_id`, or its file holds session_meta records of other sessions, or it shares
       ten or more id-bearing records with a session that started earlier. In the first
       REPLAY_WINDOW_S seconds of the file, the stretch from line 2 to the last response_item or
       id-bearing record that also exists in a source session (any copy, written before the fork)
       is the copied history.
       Every record in that stretch gets `fork_history`; those whose content exists in a source
       session also get `replayed`.
    B. Anywhere in a file, a record that carries an id (call_id, item id, message id) and has the
       same content as a record of a session that started earlier gets `replayed`.
    C. A user-role record keeps the mark only when a chosen copy of an earlier-starting session holds
       the same record or a user-role record with the same main text block. This keeps one unmarked
       copy of every prompt in the warehouse even when the source session's chosen copy was rewritten
       by Codex and no longer holds the record.

    Returns {sid: (region_end_index, bytes: 1 per record that is replayed)} and summary counts.
    """
    start = {sid: session_start(w) for sid, w in winners.items()}
    order = lambda sid: (start[sid] if start[sid] == start[sid] else float("inf"), sid)

    # earliest session holding each id-bearing record (chosen copies only)
    first_owner, shared = {}, collections.defaultdict(set)
    for sid in sorted(winners, key=order):
        w = winners[sid]
        d, hid = _chunks8(w["rec_d"]), w["has_id"]
        for i in range(len(d)):
            if hid[i]:
                o = first_owner.setdefault(d[i], sid)
                if o != sid:
                    shared[sid].add(d[i])

    def parents(sid):
        out = []
        for c in by.get(sid, ()):
            for p in [c["meta0"].get("forked_from_id")] + c["foreign"]:
                if p and p != sid and p not in out:
                    out.append(p)
        return out

    linked = collections.defaultdict(list)

    def ancestors(sid):
        seen, stack = [], parents(sid) + linked.get(sid, [])
        while stack:
            p = stack.pop()
            if p in seen or p == sid:
                continue
            seen.append(p)
            stack.extend(parents(p) + linked.get(p, []))
        return seen

    for sid in sorted(shared, key=order):           # no fork link reaches the owner, but ten or more shared records
        cnt = collections.Counter(first_owner[d] for d in shared[sid])
        known = set(ancestors(sid))
        for o, k in sorted(cnt.items()):
            if k >= 10 and o not in known:
                linked[sid].append(o)

    out, summ = {}, collections.Counter()
    seen_rec, seen_user_block = set(), set()        # from chosen copies of sessions that started earlier
    for sid in sorted(winners, key=order):
        w = winners[sid]
        n = w["n"]
        d, isri, hid = _chunks8(w["rec_d"]), w["is_ri"], w["has_id"]
        ts = array.array("d"); ts.frombytes(w["rec_ts"])
        flags = bytearray(n)
        end = 0
        anc = ancestors(sid)
        if anc:
            summ["sessions_with_source_sessions"] += 1
            if any(a not in by for a in anc):
                summ["sessions_with_a_source_session_missing_from_lake"] += 1
            if linked.get(sid):
                summ["sessions_linked_by_shared_records_only"] += 1
            t0 = ts[0] if n else float("nan")
            src_all = set()
            for a in anc:
                for c in by.get(a, ()):
                    cts = array.array("d"); cts.frombytes(c["rec_ts"])
                    cd = _chunks8(c["rec_d"])
                    for i in range(len(cd)):
                        if not cts[i] > t0 + SOURCE_SLACK_S:      # NaN timestamps stay in
                            src_all.add(cd[i])
            for i in range(1, n):
                if ts[i] > t0 + REPLAY_WINDOW_S:
                    break
                if (isri[i] or hid[i]) and d[i] in src_all:
                    end = i
            # session_meta.subagent_history_start_ordinal is the marker Codex writes for the first record
            # after the copied history. It is compared only when it points inside the file, because
            # rewritten old files carry the record count there.
            shso = w["meta0"].get("subagent_history_start_ordinal")
            own_start = shso if isinstance(shso, int) and 0 < shso < n else None
            if end and own_start and 0 <= own_start - 1 - end <= 8:
                summ["region_end_agrees_with_codex_marker"] += 1
            for i in range(1, end + 1):
                if d[i] in src_all:
                    flags[i] = 1
            if end:
                summ["sessions_with_copied_history"] += 1
                summ["records_in_copied_history"] += end
        for i in range(n):                                        # test B
            if hid[i] and not flags[i] and first_owner.get(d[i], sid) != sid:
                flags[i] = 1
                summ["replayed_by_shared_id_outside_copied_history"] += 1
        for i, main in w["user_main"]:                            # test C
            if flags[i]:
                if d[i] in seen_rec or main in seen_user_block:
                    summ["replayed_user_records"] += 1
                else:
                    flags[i] = 0
                    summ["user_records_left_unmarked_no_earlier_chosen_copy"] += 1
        seen_rec.update(d)
        seen_user_block.update(w["user_text_d"])
        k = sum(flags)
        if k or end:
            out[sid] = (end, bytes(flags))
            summ["replayed_records"] += k
            summ["sessions_with_replayed_records"] += 1 if k else 0
    return out, dict(summ)


# ----------------------------------------------------------------------------- state database (titles, parents)

def load_state():
    """Thread names, spawn edges, a few thread facts, and the list of sessions the desktop app
    imported from other agents (Claude Code), from the app's state database."""
    out = {"threads": {}, "edges": {}, "imports": {}}
    if not os.path.exists(STATE_DB):
        return out
    con = sqlite3.connect(f"file:{STATE_DB}?mode=ro&immutable=1", uri=True)
    con.row_factory = sqlite3.Row
    sections = {r["id"]: r["name"] for r in con.execute("select id, name from thread_sections")}
    projects = {r["id"]: r["name"] for r in con.execute("select id, name from projects")}
    for r in con.execute("select * from threads"):
        r = dict(r)
        facts = {k: r.get(k) for k in ("name", "archived", "model", "reasoning_effort", "agent_nickname", "agent_role",
                                       "agent_path", "memory_mode", "tokens_used", "thread_source", "originator",
                                       "is_pinned", "created_at_ms", "updated_at_ms", "git_branch", "git_origin_url")
                 if r.get(k) not in (None, "")}
        if r.get("title") and r["title"] != r.get("first_user_message"):
            facts["title"] = r["title"]            # otherwise `title` only repeats the first prompt
        if r.get("thread_section_id"):
            facts["section"] = sections.get(r["thread_section_id"])
        if r.get("project_id"):
            facts["project"] = projects.get(r["project_id"])
        out["threads"][r["id"]] = facts
    for r in con.execute("select parent_thread_id, child_thread_id, status from thread_spawn_edges"):
        out["edges"][r["child_thread_id"]] = (r["parent_thread_id"], r["status"])
    for r in con.execute("select import_id, completed_at_ms, successes, provider_id from external_agent_config_imports"):
        try:
            items = json.loads(r["successes"])
        except ValueError:
            continue
        for it in items if isinstance(items, list) else []:
            if isinstance(it, dict) and it.get("item_type") == "SESSIONS" and it.get("target"):
                out["imports"][it["target"]] = {"provider": r["provider_id"], "source": it.get("source"), "title": it.get("title"),
                                                "import_id": r["import_id"], "completed_at_ms": r["completed_at_ms"]}
    con.close()
    return out


# ----------------------------------------------------------------------------- pass 4: write events

B64_RX = re.compile(r"^[A-Za-z0-9+/=]{256}")


class Scrub:
    """Copies of structured content for content_json, minus base64 binary image/file data.
    Opaque provider fields (encrypted_content, signature, thought_signature, redacted_thinking)
    are preserved 100% verbatim per INV-06. `text` is never touched."""

    def __init__(self):
        self.encrypted_chars = self.base64_chars = 0

    def image(self, url):
        """Attachment entry for an image reference (data URL, http URL, or path)."""
        if isinstance(url, str) and url.startswith("data:") and "," in url[:200]:
            head = url[:url.index(",")]
            return {"type": "image", "mime": head[5:].split(";")[0], "encoding": "base64", "chars": len(url),
                    "sha1": hashlib.sha1(url.encode("utf-8", "surrogatepass")).hexdigest()[:16]}
        return {"type": "image", "url": url}

    def b64(self, s, label="base64"):
        self.base64_chars += len(s)
        return f"[omitted {label}: {len(s)} chars, sha1 {hashlib.sha1(s.encode('utf-8', 'surrogatepass')).hexdigest()[:16]}]"

    def __call__(self, v, key=None):
        if isinstance(v, dict):
            return {k: self(x, k) for k, x in v.items()}
        if isinstance(v, list):
            return [self(x, key) for x in v]
        if isinstance(v, str) and len(v) > 256:
            if key == "encrypted_content":
                # INV-06: preserve raw opaque encrypted_content verbatim at 100% byte fidelity.
                self.encrypted_chars += len(v)
                return v
            if v.startswith("data:") and ";base64," in v[:120]:
                return self.b64(v, v[:v.index(",")])
            if key in ("result", "b64_json") and len(v) > 4096 and B64_RX.match(v):
                return self.b64(v)
        return v


def _safe(s):
    """pyarrow cannot store lone surrogates. Return (string, changed)."""
    if s is None or s.isascii():
        return s, False
    try:
        s.encode("utf-8")
        return s, False
    except UnicodeEncodeError:
        return s.encode("utf-8", "surrogatepass").decode("utf-8", "replace"), True


def _jtext(v):
    return v if isinstance(v, str) else json.dumps(v, ensure_ascii=False, separators=(",", ":"), default=str)


def _join(parts):
    return "\n".join(parts) if parts else None


def _less(obj, text):
    """content_json copy of a finished command: fields that repeat `text` exactly are replaced by a note."""
    if not isinstance(text, str) or len(text) < 200:
        return obj
    return {k: ("[same as text]" if isinstance(v, str) and v == text else v) for k, v in obj.items()}


def _mcp_text(result):
    """Text blocks of an MCP tool result ({content:[...]}, sometimes wrapped in Ok/Err)."""
    if isinstance(result, dict) and isinstance(result.get("Ok"), dict):
        result = result["Ok"]
    if isinstance(result, dict) and "Err" in result:
        return _jtext(result["Err"])
    if isinstance(result, dict) and isinstance(result.get("content"), list):
        return _join([b.get("text") or "" for b in result["content"] if isinstance(b, dict) and b.get("type") == "text"])
    return None


class SessionEmitter:
    def __init__(self, w, info, stats):
        self.w, self.info, self.stats = w, info, stats
        self.sid = info["sid"]
        self.scrub = Scrub()
        self.seq = 0
        self.model = info["first_model"]              # until the first turn_context is read; flagged model_inferred
        self.model_seen = False
        self.import_turn = False                      # inside a turn the app imported from another agent
        self.cwd = info["meta0"].get("cwd")
        self.git_branch = (info["meta0"].get("git") or {}).get("branch") if isinstance(info["meta0"].get("git"), dict) else None
        m = info["meta0"]
        self.sflags = {k: m.get(k) for k in SESSION_FLAG_KEYS if m.get(k) is not None}
        if m.get("source") is not None:
            self.sflags["source"] = source_label(m["source"])
        if info["imported"]:                          # the app built (part of) this session from another agent's files
            self.sflags["session_imported_from"] = info["imported"].get("provider") or "external"
        self.base = dict(client=info["client"], account=m.get("creator_account_id"), host=info["host"], session_id=self.sid,
                         session_title=info["title"], parent_session_id=info["parent"], is_subagent=info["is_subagent"],
                         lake_path=info["lake_path"])
        self.replayed, self.fork_end = info["replayed"], info["fork_end"]
        self.off = info["off_ranges"]
        self.ri_reasoning_digests = info.get("ri_reasoning_digests") or {}
        self.base_instr_sha = None

    # -- one event
    def ev(self, line, idx, tag, rec, role, kind, text=None, cj=None, att=None, flags=None, native=None, parent=None,
           model=None, ptype=None):
        f = {"record": rec.get("type") if isinstance(rec, dict) else None}
        if ptype is not None:
            f["payload"] = ptype
        if flags:
            f.update({k: v for k, v in flags.items() if v is not None})
        md = rec.get("metadata") if isinstance(rec, dict) else None
        if isinstance(md, dict):                     # flags Codex itself put on the record
            for k, v in md.items():
                if v is not None:
                    f[k] = v
        if idx is not None:
            if self.replayed and self.replayed[idx]:
                f["replayed"] = True
            if 0 < idx <= self.fork_end:
                f["fork_history"] = True
        if self.import_turn:
            f["imported_turn"] = True
            model = None                             # the text came from the other agent; Codex names no model for it
        elif model is not None and not self.model_seen:
            f["model_inferred"] = True
        f.update(self.sflags)
        on_main = True
        if idx is not None and self.off:
            for a, b in self.off:
                if a <= idx < b:
                    on_main = False
                    break
        if text == "":
            text = None
        text, bad1 = _safe(text)
        cjs, bad2 = _safe(js(cj))
        if bad1 or bad2:
            f["lone_surrogates_replaced"] = True
            self.stats["events_with_lone_surrogates_replaced"] += 1
        locator = f"line:{line}" + (f"#{tag}" if tag else "")
        self.w.add(event_id=eid("codex", self.sid, locator), seq=self.seq, native_id=native, parent_native_id=parent,
                   on_main_path=on_main, ts_utc=to_ts(rec.get("timestamp")) if isinstance(rec, dict) else None,
                   role=role, kind=kind, model=model, text=text, content_json=cjs, attachments=js(att),
                   source_flags=js(f), cwd=self.cwd, git_branch=self.git_branch, locator=locator, **self.base)
        self.seq += 1
        self.stats[("rk", role, kind)] += 1
        if f.get("replayed"):
            self.stats["events_replayed"] += 1
            if role == "user":
                self.stats["user_events_replayed"] += 1
        if f.get("fork_history"):
            self.stats["events_fork_history"] += 1
        if f.get("imported_turn"):
            self.stats["events_imported_turn"] += 1
            if role == "user":
                self.stats["user_events_imported_turn"] += 1
        if not on_main:
            self.stats["events_off_main_path"] += 1

    # -- content blocks of a message
    def blocks(self, content):
        texts, att, plain = [], [], True
        if isinstance(content, str):
            return [content], att, True
        for b in content or []:
            if not isinstance(b, dict):
                plain = False
                att.append({"type": "unknown", "raw": self.scrub(b)})
                continue
            bt = b.get("type")
            if bt in ("input_text", "output_text", "text", "Text") and isinstance(b.get("text"), str):
                texts.append(b["text"])
                if any(v not in (None, [], {}, "") for k, v in b.items() if k not in ("type", "text")):
                    plain = False
            elif bt in ("input_image", "image"):
                plain = False
                a = self.scrub.image(b.get("image_url"))
                if b.get("detail"):
                    a["detail"] = b["detail"]
                att.append(a)
            elif bt == "local_image":
                plain = False
                att.append({"type": "image", "path": b.get("path")})
            elif bt in ("skill", "mention"):
                plain = False
                att.append({"type": bt, "name": b.get("name"), "path": b.get("path")})
            else:
                plain = False
                att.append({"type": bt or "unknown", "raw": self.scrub(b)})
        return texts, att, plain and len(texts) == 1

    def record_flags(self, pl):
        f = {}
        p = pl.get("internal_chat_message_metadata_passthrough")
        if isinstance(p, dict):
            if p.get("turn_id"):
                f["turn_id"] = p["turn_id"]
            if p.get("content_item_kinds") is not None:
                f["content_item_kinds"] = p["content_item_kinds"]
            if p.get("content_item_metadata") is not None:
                f["content_item_metadata"] = p["content_item_metadata"]
        md = pl.get("metadata")
        if isinstance(md, dict) and md.get("turn_id"):
            f.setdefault("turn_id", md["turn_id"])
        if pl.get("status") not in (None, "completed"):
            f["status"] = pl["status"]
        return f

    # -- one raw record
    def record(self, line, idx, rec):
        rtype, pl = rec.get("type"), rec.get("payload")
        if not isinstance(pl, dict):
            self.stats[("unknown", "payload_not_object", str(rtype))] += 1
            return self.ev(line, idx, None, rec, "meta", "meta", cj=self.scrub(rec))
        pt = pl.get("type")
        item = (pl.get("item") or {}).get("type") if rtype == "event_msg" and pt == "item_completed" and isinstance(pl.get("item"), dict) else None
        self.stats[("shape", str(rtype), str(pt or ""), str(item or pl.get("role") or ""))] += 1
        ev = lambda *a, **k: self.ev(line, idx, *a, ptype=pt, **k)
        if rtype == "session_meta":
            return self.session_meta(line, idx, rec, pl)
        if rtype == "turn_context":
            self.model = pl.get("model") or self.model
            self.model_seen = True
            self.cwd = pl.get("cwd") or self.cwd
            return self.ev(line, idx, None, rec, "meta", "meta", cj=pl, flags={"turn_id": pl.get("turn_id")})
        if rtype == "response_item":
            return self.response_item(line, idx, rec, pl, pt)
        if rtype == "event_msg":
            return self.event_msg(line, idx, rec, pl, pt)
        if rtype == "compacted":
            return self.ev(line, idx, None, rec, "meta", "compaction_summary", text=pl.get("message") or None, cj=self.scrub(pl))
        if rtype == "realtime_item":
            if pt not in KNOWN_REALTIME:
                self.stats[("unknown", "realtime_item", str(pt))] += 1
                return ev(None, rec, "meta", "meta", cj=self.scrub(rec))
            fl = {"realtime_session_id": pl.get("realtime_session_id")}
            if pt == "transcript_segment":
                role = pl.get("role") or "meta"
                return ev(None, rec, role, "message", text=pl.get("text"), flags=fl, native=pl.get("id"))   # voice transcript
            return ev(None, rec, "meta", "meta", cj=self.scrub(pl), flags=fl, native=pl.get("id"))
        if rtype in KNOWN_TOP:               # world_state, token_usage_record, inter_agent_communication_metadata, retained_context
            return self.ev(line, idx, None, rec, "meta", "meta", cj=self.scrub(pl), ptype=pt)
        self.stats[("unknown", "record_type", str(rtype))] += 1
        return self.ev(line, idx, None, rec, "meta", "meta", cj=self.scrub(rec))

    def session_meta(self, line, idx, rec, pl):
        bi = pl.get("base_instructions")
        bi_text = bi.get("text") if isinstance(bi, dict) else (bi if isinstance(bi, str) else None)
        sha = hashlib.sha1(bi_text.encode("utf-8", "surrogatepass")).hexdigest()[:16] if bi_text else None
        facts = {k: v for k, v in pl.items() if k != "base_instructions"}
        if isinstance(bi, dict):
            facts["base_instructions"] = {**{k: v for k, v in bi.items() if k != "text"}, "text_chars": len(bi_text or ""), "text_sha1": sha}
        if idx == 0:
            self.base_instr_sha = sha
            cj = {"session_meta": self.scrub(facts), "rollout_copies": self.info["copies"]}
            if self.info["title"]:
                cj["title"] = self.info["title"]
            if self.info["state"]:
                cj["state_db"] = self.info["state"]
            if self.info["spawn_edge"]:
                cj["spawn_edge"] = {"parent_thread_id": self.info["spawn_edge"][0], "status": self.info["spawn_edge"][1]}
            if self.info["imported"]:
                cj["imported"] = self.info["imported"]
            self.ev(line, idx, None, rec, "meta", "meta", cj=cj)
            if bi_text:
                self.ev(line, idx, "base_instructions", rec, "system", "system_prompt", text=bi_text)
            return
        # later session_meta: the same session again after a resume, or a parent's session_meta copied by a fork
        fl = {}
        if pl.get("id") and pl.get("id") != self.sid:
            fl["session_meta_of"] = pl["id"]
        if bi_text and sha != self.base_instr_sha:
            facts["base_instructions"]["text"] = bi_text       # differs from line 1, so keep it here
        self.ev(line, idx, None, rec, "meta", "meta", cj=self.scrub(facts), flags=fl)

    def response_item(self, line, idx, rec, pl, pt):
        ev = lambda *a, **k: self.ev(line, idx, *a, ptype=pt, **k)
        fl = self.record_flags(pl)
        if pt not in KNOWN_RESPONSE:
            self.stats[("unknown", "response_item", str(pt))] += 1
            return ev(None, rec, pl.get("role") or "meta", "meta", cj=self.scrub(rec), flags=fl)
        if pt == "message":
            role = pl.get("role") or "meta"
            texts, att, plain = self.blocks(pl.get("content"))
            kind = "context_injection" if role == "developer" else "system_prompt" if role == "system" else "message"
            if pl.get("phase"):
                fl["phase"] = pl["phase"]
            return ev(None, rec, role, kind, text=_join(texts), cj=None if plain else self.scrub(pl), att=att, flags=fl,
                      native=pl.get("id"), model=self.model if role == "assistant" else None)
        if pt == "reasoning":
            summary = pl.get("summary") or []
            texts = [b.get("text") or "" for b in summary if isinstance(b, dict) and isinstance(b.get("text"), str)]
            content = pl.get("content")
            if isinstance(content, list):
                texts += [b.get("text") or "" for b in content if isinstance(b, dict) and isinstance(b.get("text"), str)]
            enc = pl.get("encrypted_content")
            if isinstance(enc, str) and enc:
                fl["encrypted"] = True
                fl["encrypted_chars"] = len(enc)
                fl["encrypted_sha256"] = hashlib.sha256(enc.encode("utf-8", "surrogatepass")).hexdigest()
            more = len(summary) > 1 or content is not None or bool(enc)
            return ev(None, rec, "assistant", "thinking", text=_join(texts), cj=self.scrub(pl) if more else None,
                      flags=fl, native=pl.get("id"), model=self.model)
        if pt in ("function_call", "custom_tool_call", "local_shell_call", "tool_search_call", "web_search_call", "image_generation_call"):
            fl["tool"] = pl.get("name") or pt.replace("_call", "")
            if pl.get("namespace"):
                fl["namespace"] = pl["namespace"]
            enc = pl.get("encrypted_content")
            if isinstance(enc, str) and enc:
                fl["encrypted"] = True
                fl["encrypted_chars"] = len(enc)
                fl["encrypted_sha256"] = hashlib.sha256(enc.encode("utf-8", "surrogatepass")).hexdigest()
            elif enc:
                fl["encrypted"] = True
            att = None
            if pt == "function_call":
                body = _jtext(pl.get("arguments"))
                cj = self.scrub(pl) if enc else None
            elif pt == "custom_tool_call":
                body = _jtext(pl.get("input"))
                cj = self.scrub(pl) if enc else None
            elif pt == "image_generation_call":
                body = _jtext({k: pl.get(k) for k in ("revised_prompt", "status") if pl.get(k) is not None})
                if isinstance(pl.get("result"), str) and pl["result"]:
                    att = [{"type": "image", "encoding": "base64", "chars": len(pl["result"]),
                            "sha1": hashlib.sha1(pl["result"].encode()).hexdigest()[:16]}]
                cj = self.scrub(pl)
            else:
                body = _jtext(pl.get("action") if pl.get("action") is not None else pl.get("arguments"))
                cj = self.scrub(pl)
            return ev(None, rec, "assistant", "tool_call", text=f"{fl['tool']}\n{body}", cj=cj, att=att, flags=fl,
                      native=pl.get("call_id") or pl.get("id"), model=self.model)
        if pt in ("function_call_output", "custom_tool_call_output", "tool_search_output"):
            if pl.get("name"):
                fl["tool"] = pl["name"]
            if pl.get("namespace"):
                fl["namespace"] = pl["namespace"]
            enc = pl.get("encrypted_content")
            if isinstance(enc, str) and enc:
                fl["encrypted"] = True
                fl["encrypted_chars"] = len(enc)
                fl["encrypted_sha256"] = hashlib.sha256(enc.encode("utf-8", "surrogatepass")).hexdigest()
            elif enc:
                fl["encrypted"] = True
            out = pl.get("output") if pt != "tool_search_output" else None
            if isinstance(out, str):
                text, att, cj = out, None, self.scrub(pl) if enc else None
            elif isinstance(out, list):
                texts, att, plain = self.blocks(out)
                text, cj = _join(texts), (self.scrub(pl) if enc else (None if plain else self.scrub(out)))
            else:
                text, att, cj = None, None, self.scrub(pl)
            return ev(None, rec, "tool", "tool_result", text=text, cj=cj, att=att, flags=fl, native=pl.get("id"), parent=pl.get("call_id"))
        if pt == "agent_message":            # a message one agent sent to another; the source gives author and recipient, no role
            texts, att, _ = self.blocks([b for b in pl.get("content") or [] if not (isinstance(b, dict) and b.get("type") == "encrypted_content")])
            fl.update(author=pl.get("author"), recipient=pl.get("recipient"))
            if any(isinstance(b, dict) and b.get("type") == "encrypted_content" for b in pl.get("content") or []):
                fl["encrypted"] = True
            return ev(None, rec, "meta", "message", text=_join(texts), cj=self.scrub(pl), att=att, flags=fl, native=pl.get("id"))
        # additional_tools, configuration_update
        return ev(None, rec, pl.get("role") or "meta", "meta", cj=self.scrub(pl), flags=fl, native=pl.get("id"))

    def event_msg(self, line, idx, rec, pl, pt):
        if pt == "task_started":                 # turns the app imported from another agent carry a fixed turn id prefix
            self.import_turn = str(pl.get("turn_id") or "").startswith(IMPORT_TURN_PREFIX)
        self.event(line, idx, rec, pl, pt)
        if pt in ("task_complete", "turn_aborted"):
            self.import_turn = False

    def event(self, line, idx, rec, pl, pt):
        ev = lambda *a, **k: self.ev(line, idx, *a, ptype=pt, **k)
        fl = {"turn_id": pl.get("turn_id") or pl.get("turnId")}
        if pt not in KNOWN_EVENT:
            self.stats[("unknown", "event_msg", str(pt))] += 1
            return ev(None, rec, "meta", "meta", cj=self.scrub(rec), flags=fl)
        if pt == "user_message":
            att = [self.scrub.image(u) for u in pl.get("images") or []]
            att += [{"type": "image", "path": p} for p in pl.get("local_images") or []]
            att += [{"type": "audio", "raw": self.scrub(a)} for a in (pl.get("audio") or []) + (pl.get("local_audio") or [])]
            more = any(pl.get(k) for k in ("images", "local_images", "text_elements", "audio", "local_audio"))
            fl["client_id"] = pl.get("client_id")
            return ev(None, rec, "user", "message", text=pl.get("message"), cj=self.scrub(pl) if more else None, att=att, flags=fl)
        if pt == "agent_message":
            fl["phase"] = pl.get("phase")
            return ev(None, rec, "assistant", "message", text=pl.get("message"), cj=self.scrub(pl) if pl.get("memory_citation") else None,
                      flags=fl, model=self.model)
        if pt == "agent_reasoning":
            return ev(None, rec, "assistant", "thinking", text=pl.get("text"), flags=fl, model=self.model)
        if pt == "item_completed":
            return self.item(line, idx, rec, pl, pt, fl)
        if pt == "turn_aborted":
            fl["reason"] = pl.get("reason")
            return ev(None, rec, "meta", "interrupt", cj=pl, flags=fl)
        call = pl.get("call_id") or pl.get("callId")
        if pt == "exec_command_end":
            text = pl.get("aggregated_output")
            if text is None:
                text = pl.get("formatted_output") if pl.get("formatted_output") is not None else pl.get("stdout")
            fl["tool"] = "exec_command"
            return ev(None, rec, "tool", "tool_result", text=text, cj=self.scrub(_less(pl, text)), flags=fl, parent=call)
        if pt == "patch_apply_end":
            fl["tool"] = "apply_patch"
            return ev(None, rec, "tool", "tool_result", text=pl.get("stdout") or pl.get("stderr"), cj=self.scrub(pl), flags=fl, parent=call)
        if pt == "mcp_tool_call_end":
            inv = pl.get("invocation") if isinstance(pl.get("invocation"), dict) else {}
            fl.update(tool=inv.get("tool"), server=inv.get("server"))
            return ev(None, rec, "tool", "tool_result", text=_mcp_text(pl.get("result")), cj=self.scrub(pl), flags=fl, parent=call)
        if pt == "web_search_end":
            fl["tool"] = "web_search"
            return ev(None, rec, "tool", "tool_result", text=pl.get("query"), cj=self.scrub(pl), flags=fl, parent=call)
        if pt == "view_image_tool_call":
            fl["tool"] = "view_image"
            return ev(None, rec, "tool", "tool_result", cj=pl, att=[{"type": "image", "path": pl.get("path")}], flags=fl, parent=call)
        if pt == "image_generation_end":
            fl["tool"] = "image_generation"
            att = []
            if isinstance(pl.get("result"), str) and pl["result"]:
                att.append({"type": "image", "encoding": "base64", "chars": len(pl["result"]),
                            "sha1": hashlib.sha1(pl["result"].encode()).hexdigest()[:16], "path": pl.get("saved_path")})
            elif pl.get("saved_path"):
                att.append({"type": "image", "path": pl["saved_path"]})
            return ev(None, rec, "tool", "tool_result", text=pl.get("revised_prompt"), cj=self.scrub(pl), att=att, flags=fl, parent=call)
        if pt == "dynamic_tool_call_request":
            fl["tool"] = pl.get("tool")
            return ev(None, rec, "assistant", "tool_call", text=f"{pl.get('tool')}\n{_jtext(pl.get('arguments'))}", cj=pl, flags=fl,
                      native=call, model=self.model)
        if pt == "dynamic_tool_call_response":
            fl["tool"] = pl.get("tool")
            texts = [b.get("text") or "" for b in pl.get("content_items") or [] if isinstance(b, dict) and isinstance(b.get("text"), str)]
            return ev(None, rec, "tool", "tool_result", text=_join(texts), cj=self.scrub(pl), flags=fl, parent=call)
        if pt == "error":
            return ev(None, rec, "meta", "meta", text=pl.get("message"), cj=pl, flags=fl)
        # token_count, task_started, task_complete, thread_*, sub_agent_activity, guardian_assessment,
        # context_compacted, collab_*, review mode markers
        return ev(None, rec, "meta", "meta", cj=self.scrub(pl), flags=fl, native=pl.get("id") if pt == "guardian_assessment" else None)

    def item(self, line, idx, rec, pl, pt, fl):
        ev = lambda *a, **k: self.ev(line, idx, *a, ptype=pt, **k)
        it = pl.get("item") if isinstance(pl.get("item"), dict) else {}
        k = it.get("type")
        fl["item"] = k
        nid = it.get("id")
        if k not in KNOWN_ITEM:
            self.stats[("unknown", "item_completed", str(k))] += 1
            return ev(None, rec, "meta", "meta", cj=self.scrub(rec), flags=fl, native=nid)
        if k == "UserMessage":
            texts, att, plain = self.blocks(it.get("content"))
            fl["client_id"] = it.get("client_id")
            return ev(None, rec, "user", "message", text=_join(texts), cj=None if plain else self.scrub(it), att=att, flags=fl, native=nid)
        if k == "AgentMessage":
            texts, att, plain = self.blocks(it.get("content"))
            fl["phase"] = it.get("phase")
            more = (not plain) or any(it.get(x) for x in ("memory_citation", "questions", "delivery"))
            return ev(None, rec, "assistant", "message", text=_join(texts), cj=self.scrub(it) if more else None, att=att, flags=fl,
                      native=nid, model=self.model)
        if k == "Reasoning":
            texts = [x for x in it.get("summary_text") or [] if isinstance(x, str)] + [x for x in it.get("raw_content") or [] if isinstance(x, str)]
            joined = _join(texts)
            has_raw = bool(it.get("raw_content"))
            if nid and nid in self.ri_reasoning_digests and not has_raw:
                if (not joined) or (_dig(joined) == self.ri_reasoning_digests[nid]):
                    fl["duplicate_of_response_item"] = True
                    return ev(None, rec, "meta", "meta", text=joined, cj=self.scrub(pl),
                              flags=fl, native=nid, model=self.model)
            return ev(None, rec, "assistant", "thinking", text=joined, cj=self.scrub(it) if has_raw else None,
                      flags=fl, native=nid, model=self.model)
        if k == "Plan":
            return ev(None, rec, "assistant", "message", text=it.get("text"), flags=fl, native=nid, model=self.model)
        if k == "HookPrompt":
            texts = [x.get("text") or "" for x in it.get("fragments") or [] if isinstance(x, dict)]
            return ev(None, rec, "meta", "context_injection", text=_join(texts), cj=self.scrub(it), flags=fl, native=nid)
        if k in ("SubAgentActivity", "ContextCompaction", "EnteredReviewMode", "ExitedReviewMode"):
            return ev(None, rec, "meta", "meta", cj=self.scrub(pl), flags=fl, native=nid)
        # the rest are finished tool runs
        text, att = None, None
        if k == "CommandExecution":
            fl["tool"] = "exec_command"
            text = it.get("aggregated_output")
            if text is None:
                text = it.get("formatted_output") if it.get("formatted_output") is not None else it.get("stdout")
        elif k == "FileChange":
            fl["tool"] = "apply_patch"
            text = it.get("stdout") or it.get("stderr")
        elif k == "McpToolCall":
            fl.update(tool=it.get("tool"), server=it.get("server"))
            text = _mcp_text(it.get("result"))
            if text is None and it.get("error") is not None:
                text = _jtext(it["error"])
        elif k == "FunctionCallOutput":
            fl.update(tool=it.get("name"), namespace=it.get("namespace"))
            text = it.get("output") if isinstance(it.get("output"), str) else None
        elif k == "DynamicToolCall":
            fl["tool"] = it.get("tool")
            text = _join([b.get("text") or "" for b in it.get("content_items") or [] if isinstance(b, dict) and isinstance(b.get("text"), str)])
        elif k == "WebSearch":
            fl["tool"] = "web_search"
            text = it.get("query")
        elif k == "Extension":
            fl["tool"] = it.get("kind")
            text = it.get("query") or it.get("revisedPrompt")
            if isinstance(it.get("result"), str) and len(it["result"]) > 4096:
                att = [{"type": "image", "encoding": "base64", "chars": len(it["result"]),
                        "sha1": hashlib.sha1(it["result"].encode()).hexdigest()[:16], "path": it.get("savedPath")}]
        elif k == "ImageView":
            fl["tool"] = "view_image"
            att = [{"type": "image", "path": it.get("path")}]
        elif k == "CollabAgentToolCall":
            fl["tool"] = it.get("tool")
        return ev(None, rec, "tool", "tool_result", text=text, cj=self.scrub(_less(it, text) if k == "CommandExecution" else it), att=att,
                  flags=fl, native=nid)


def emit_batch(args):
    """Worker: write the events of a list of sessions into one set of Parquet files per batch."""
    batch_no, sessions, stage_dir = args
    w = EventWriter("codex", name=f"codex-{batch_no:04d}", stage_dir=stage_dir, preserve_history=False)
    stats = collections.Counter()
    tmin = tmax = None
    for info in sessions:
        em = SessionEmitter(w, info, stats)
        users_raw = 0
        idx = 0
        for line_no, raw in enumerate(lines_of(_lake_abs(info["rel"])), 1):
            s = raw.rstrip(b"\r\n")
            if not s.strip():
                continue
            try:
                rec = json.loads(s)
            except ValueError:
                stats[("unparsed", "bad_json_line")] += 1
                em.ev(line_no, idx, None, {}, "meta", "meta", text=s.decode("utf-8", "replace"), flags={"parse_error": True})
                idx += 1
                continue
            if not isinstance(rec, dict):
                stats[("unparsed", "line_not_object")] += 1
                em.ev(line_no, idx, None, {}, "meta", "meta", text=s.decode("utf-8", "replace"), flags={"parse_error": True})
                idx += 1
                continue
            if idx == 0 and rec.get("type") != "session_meta":      # contract rule 7 still needs a seq 0 fact row
                em.ev(0, None, "session", {"type": "synthetic"}, "meta", "meta",
                      cj={"rollout_copies": info["copies"], "title": info["title"], "state_db": info["state"]})
            if is_user_record(rec.get("type"), rec.get("payload")):
                users_raw += 1
            ts = rec.get("timestamp")
            if ts:
                tmin = ts if tmin is None or ts < tmin else tmin
                tmax = ts if tmax is None or ts > tmax else tmax
            em.record(line_no, idx, rec)
            idx += 1
        stats["records"] += idx
        stats["user_records_raw"] += users_raw
        stats["encrypted_chars_preserved"] += em.scrub.encrypted_chars
        stats["base64_chars_left_out"] += em.scrub.base64_chars
        stats["sessions"] += 1
    w.close()
    return stats, tmin, tmax


def client_of(originator):
    if originator in DESKTOP_ORIGINATORS:
        return "desktop"
    if originator in CLI_ORIGINATORS:
        return "cli"
    if originator and "vscode" in str(originator).lower():
        return "ide"
    return None


def session_infos(by, winners, replays, state):
    infos = []
    for sid, w in winners.items():
        m = w["meta0"]
        src = m.get("source")
        facts = state["threads"].get(sid) or {}
        edge = state["edges"].get(sid)
        names = [c["thread_name"] for c in sorted(by[sid], key=rank_copy) if c["thread_name"]]
        imported = state["imports"].get(sid)
        if imported is None and any(c["external_import"] for c in by[sid]):
            imported = {"provider": None, "marker": f"turn ids start with {IMPORT_TURN_PREFIX}"}
        title = facts.get("name") or facts.get("title") or (names[0] if names else None) or (imported or {}).get("title")
        parent = m.get("parent_thread_id") or spawn_parent(src) or (edge[0] if edge else None) or m.get("forked_from_id")
        is_sub = (isinstance(src, dict) and "subagent" in src) or m.get("thread_source") == "subagent" \
            or bool(m.get("parent_thread_id")) or edge is not None
        end, flags = replays.get(sid, (0, None))
        infos.append({"sid": sid, "rel": w["rel"], "lake_path": lake_rel(_lake_abs(w["rel"])), "host": host_of(w["rel"])[0],
                      "meta0": m, "first_model": w["first_model"], "client": client_of(m.get("originator")), "title": title,
                      "parent": parent, "is_subagent": bool(is_sub),
                      "state": facts, "spawn_edge": edge, "imported": imported, "copies": len(by[sid]), "replayed": flags, "fork_end": end,
                      "off_ranges": w["off_ranges"], "ri_reasoning_digests": w.get("ri_reasoning_digests") or {}, "bytes": w["bytes"]})
    return infos


def make_batches(infos, target):
    infos = sorted(infos, key=lambda x: -x["bytes"])
    batches, cur, size = [], [], 0
    for x in infos:
        if cur and size + x["bytes"] > target:
            batches.append(cur); cur, size = [], 0
        cur.append(x); size += x["bytes"]
    if cur:
        batches.append(cur)
    return batches


# ----------------------------------------------------------------------------- prompt history

def read_history(titles, winners):
    """history.jsonl: one line per prompt typed at the terminal, {session_id, ts, text}."""
    files = []
    single = os.environ.get("AICORPUS_SNAPSHOT_ONLY") == "1"
    for rel, host in HISTORY_FILES:
        candidates = [os.path.join(RAW, rel)] if single else snapshot_paths(rel, newest_first=True)
        for path in candidates:
            if not os.path.exists(path):
                continue
            rows, bad = collections.defaultdict(list), 0
            with open(path, "rb") as f:
                for n, raw in enumerate(f, 1):
                    if not raw.strip():
                        continue
                    try:
                        r = json.loads(raw)
                        rows[r["session_id"]].append((n, r.get("ts"), r.get("text"), r))
                    except (ValueError, KeyError, TypeError):
                        bad += 1
            files.append({"rel": lake_rel(path), "host": host, "rows": rows, "bad": bad})
    sessions = collections.defaultdict(list)
    for fi, f in enumerate(files):
        for sid in f["rows"]:
            sessions[sid].append(fi)
    w = EventWriter("codexHistory")
    report, summ = {}, collections.Counter()
    tmin = tmax = None
    for sid, fis in sessions.items():
        fis.sort(key=lambda fi: (-len(files[fi]["rows"][sid]), fi))
        win = files[fis[0]]
        rows = win["rows"][sid]
        key = lambda rs: [(t, x) for _, t, x, _ in rs]
        cands = []
        for fi in fis:
            other = files[fi]["rows"][sid]
            rel = "chosen" if fi == fis[0] else "identical" if key(other) == key(rows) else \
                "prefix" if key(rows)[:len(other)] == key(other) else "not_prefix"
            cands.append({"path": lake_rel(_lake_abs(files[fi]["rel"])), "records": len(other), "relation": rel})
            if fi != fis[0]:
                summ["copies_" + rel] += 1
        if len(fis) > 1:
            summ["sessions_with_several_copies"] += 1
        lake_path = lake_rel(_lake_abs(win["rel"]))
        report[sid] = {"chosen": lake_path, "candidates": cands}
        roll = winners.get(sid)
        base = dict(client="cli", host=win["host"], session_id=sid, session_title=titles.get(sid), is_subagent=False,
                    on_main_path=True, lake_path=lake_path, cwd=(roll["meta0"].get("cwd") if roll else None))
        w.add(event_id=eid("codexHistory", sid, "meta"), seq=0, role="meta", kind="meta", ts_utc=to_ts(rows[0][1]),
              content_json=js({"history_file": lake_path, "prompts": len(rows), "copies": len(fis),
                               "rollout_session_in_lake": roll is not None}),
              source_flags=js({"record": "history_session"}), locator=f"line:{rows[0][0]}", **base)
        for seq, (n, ts, text, r) in enumerate(rows, 1):
            extra = {k: v for k, v in r.items() if k not in ("session_id", "ts", "text")}
            text, changed = _safe(text if isinstance(text, str) else _jtext(text))
            fl = {"record": "history"}
            if changed:
                fl["lone_surrogates_replaced"] = True
            w.add(event_id=eid("codexHistory", sid, f"line:{n}"), seq=seq, role="user", kind="message", ts_utc=to_ts(ts),
                  text=text if text != "" else None, content_json=js(extra), source_flags=js(fl), locator=f"line:{n}", **base)
            summ["prompts"] += 1
            d = to_ts(ts)
            if d:
                tmin = d if tmin is None or d < tmin else tmin
                tmax = d if tmax is None or d > tmax else tmax
        summ["sessions"] += 1
        summ["sessions_host_" + win["host"]] += 1
    summ["unparsed_lines"] = sum(f["bad"] for f in files)
    total = w.close()
    return report, dict(summ, events=total, first_ts=str(tmin), last_ts=str(tmax),
                        files={f["rel"]: sum(len(v) for v in f["rows"].values()) for f in files})


# ----------------------------------------------------------------------------- thread history database cross-check

def cross_check_thread_db(by):
    """Does the desktop app's thread history database hold anything the rollout files lack?"""
    if not (os.path.exists(STATE_DB) and os.path.exists(THREAD_DB)):
        return {"present": False}
    st = sqlite3.connect(f"file:{STATE_DB}?mode=ro&immutable=1", uri=True)
    th = sqlite3.connect(f"file:{THREAD_DB}?mode=ro&immutable=1", uri=True)
    threads = [r[0] for r in st.execute("select id from threads")]
    ids = collections.defaultdict(set); texts = collections.defaultdict(set)
    for sid, cs in by.items():
        for c in cs:
            ids[sid] |= c["item_ids"]; texts[sid] |= c["user_text_d"]
    out = collections.Counter()
    out["state_threads"] = len(threads)
    out["state_threads_with_rollout_in_lake"] = sum(1 for t in threads if t in by)
    out["state_threads_named"] = st.execute("select count(*) from threads where name is not null and name <> ''").fetchone()[0]
    out["state_spawn_edges"] = st.execute("select count(*) from thread_spawn_edges").fetchone()[0]
    missing_threads = set()
    for tid, iid, ity, ij in th.execute("select thread_id, item_id, item_type, item_json from thread_items"):
        out["thread_items"] += 1
        if tid not in by:
            missing_threads.add(tid)
            out["thread_items_in_threads_without_rollout"] += 1
            continue
        if _dig(iid) in ids[tid]:
            out["thread_items_id_found_in_rollout"] += 1
        if ity == "userMessage":
            out["thread_user_messages"] += 1
            try:
                blocks = [b.get("text") or "" for b in json.loads(ij).get("content") or [] if isinstance(b, dict) and b.get("type") == "text"]
            except ValueError:
                blocks = None
            if blocks is not None and all(_dig(b) in texts[tid] for b in blocks):
                out["thread_user_messages_text_found_in_rollout"] += 1
    for tid, iid in th.execute("select thread_id, item_id from thread_realtime_items"):
        out["thread_realtime_items"] += 1
        if tid in by and _dig(iid) in ids[tid]:
            out["thread_realtime_items_id_found_in_rollout"] += 1
    out["thread_item_threads"] = th.execute("select count(distinct thread_id) from thread_items").fetchone()[0]
    out["thread_item_threads_without_rollout"] = len(missing_threads)
    st.close(); th.close()
    return dict(out, present=True, threads_without_rollout=sorted(missing_threads | {t for t in threads if t not in by}))


# ----------------------------------------------------------------------------- main

def main():
    t_start = time.time()
    os.makedirs(REPORTS, exist_ok=True)
    stage_dir = os.path.join(EVENTS_DIR, "product=codex", f".stage-run-{os.getpid()}")
    os.makedirs(stage_dir, exist_ok=True)

    files = find_rollouts()
    if not files:
        sys.exit("no Codex rollout files found in the lake")
    unknown_host = [f for f in files if host_of(f)[0] is None]
    files.sort(key=lambda p: -os.path.getsize(_lake_abs(p)))
    with Pool(WORKERS) as pool:
        scans = list(pool.imap_unordered(scan_copy, files, chunksize=1))
    print(f"[codex] scanned {len(scans)} rollout copies, {sum(c['n'] for c in scans)} records, {time.time() - t_start:.0f}s", flush=True)

    by, winners, copies_report, hermes = choose_copies(scans)
    with open(os.path.join(REPORTS, "codexCopies.json"), "w") as f:
        json.dump(copies_report, f, indent=1, sort_keys=True)
    rel_counts = collections.Counter(c["relation"] for s in copies_report.values() for c in s["candidates"] if c["relation"] != "chosen")
    several = sum(1 for s in copies_report.values() if len(s["candidates"]) > 1)

    replays, replay_summary = find_replays(by, winners)
    state = load_state()
    infos = session_infos(by, winners, replays, state)
    total_bytes = sum(x["bytes"] for x in infos)
    batches = make_batches(infos, max(64 << 20, total_bytes // (WORKERS * 6)))
    print(f"[codex] {len(winners)} sessions chosen ({several} had several copies), {len(batches)} batches, "
          f"{total_bytes / 1e9:.1f} GB to read", flush=True)

    stats = collections.Counter()
    tmin = tmax = None
    with Pool(WORKERS) as pool:
        batch_args = [(i, b, stage_dir) for i, b in enumerate(batches)]
        for st, a, b in pool.imap_unordered(emit_batch, batch_args, chunksize=1):
            stats.update(st)
            tmin = a if tmin is None or (a and a < tmin) else tmin
            tmax = b if tmax is None or (b and b > tmax) else tmax
    commit_info = commit_product_batches("codex", stage_dir, preserve_history=True)
    events = sum(v for k, v in stats.items() if isinstance(k, tuple) and k[0] == "rk")
    print(f"[codex] wrote {events} events for {stats['sessions']} sessions (commit={commit_info}), {time.time() - t_start:.0f}s", flush=True)

    titles = {x["sid"]: x["title"] for x in infos if x["title"]}
    hist_report, hist_summary = read_history(titles, winners)
    with open(os.path.join(REPORTS, "codexHistoryCopies.json"), "w") as f:
        json.dump(hist_report, f, indent=1, sort_keys=True)

    db = cross_check_thread_db(by)
    if db.get("threads_without_rollout"):
        print(f"[codex] WARNING: {len(db['threads_without_rollout'])} threads in the app databases have no rollout file; "
              "they are not emitted. See reports/codexRun.json", flush=True)

    run = {
        "rollout_copies_found": len(scans), "rollout_records_all_copies": sum(c["n"] for c in scans),
        "copies_in_folder_without_host_rule": unknown_host,
        "unreadable_copies": [{"path": c["rel"], "error": c["err"]} for c in scans if c["err"]],
        "skipped_hermes": {"sessions": len(hermes), "files": sum(len(by[s]) for s in hermes),
                           "files_by_folder": dict(collections.Counter(HOST_RULES[host_of(c["rel"])[1]][0] if host_of(c["rel"])[0] else "other"
                                                                       for s in hermes for c in by[s])),
                           "paths": sorted(c["rel"] for s in hermes for c in by[s])},
        "sessions": len(winners), "sessions_with_several_copies": several,
        "copies_not_chosen_by_relation": dict(rel_counts),
        "sessions_where_a_copy_not_chosen_has_user_text_missing_from_chosen": {
            sid: [c for c in s["candidates"] if c["user_records_not_in_chosen"]]
            for sid, s in copies_report.items() if any(c["user_records_not_in_chosen"] for c in s["candidates"])},
        "sessions_by_host": dict(collections.Counter(x["host"] for x in infos)),
        "sessions_is_subagent": sum(1 for x in infos if x["is_subagent"]), "sessions_with_title": len(titles),
        "sessions_imported_from_other_agents": dict(collections.Counter((x["imported"].get("provider") or "external") for x in infos if x["imported"])),
        "imported_turn_events": {"all": stats["events_imported_turn"], "user": stats["user_events_imported_turn"]},
        "chosen_copies_with_one_timestamp_on_every_record": sum(1 for w in winners.values() if w["n"] > 20 and w["distinct_ts"] == 1),
        "records_read": stats["records"], "events": events,
        "events_by_role_kind": {f"{k[1]}/{k[2]}": v for k, v in sorted(stats.items(), key=str) if isinstance(k, tuple) and k[0] == "rk"},
        "user_records_raw": stats["user_records_raw"],
        "user_events": sum(v for k, v in stats.items() if isinstance(k, tuple) and k[0] == "rk" and k[1] == "user"),
        "first_ts": tmin, "last_ts": tmax,
        "unknown_record_types": {f"{k[1]}:{k[2]}": v for k, v in stats.items() if isinstance(k, tuple) and k[0] == "unknown"},
        "record_shapes": {"/".join(x for x in k[1:] if x): v for k, v in sorted(stats.items(), key=lambda kv: -kv[1] if isinstance(kv[0], tuple) and kv[0][0] == "shape" else 0)
                          if isinstance(k, tuple) and k[0] == "shape"},
        "unparsed": {k[1]: v for k, v in stats.items() if isinstance(k, tuple) and k[0] == "unparsed"},
        "replay": dict(replay_summary, events_replayed=stats["events_replayed"], user_events_replayed=stats["user_events_replayed"],
                       events_fork_history=stats["events_fork_history"]),
        "rolled_back": {"markers": sum(w["rollbacks"] for w in winners.values()),
                        "markers_not_applied": sum(w["rollbacks_unhandled"] for w in winners.values()),
                        "events_off_main_path": stats["events_off_main_path"]},
        "preserved_in_content_json": {"encrypted_chars": stats["encrypted_chars_preserved"]},
        "left_out_of_content_json": {"encrypted_chars": 0, "base64_chars": stats["base64_chars_left_out"]},
        "events_with_lone_surrogates_replaced": stats["events_with_lone_surrogates_replaced"],
        "history": hist_summary, "thread_database": db, "seconds": round(time.time() - t_start),
    }
    with open(os.path.join(REPORTS, "codexRun.json"), "w") as f:
        json.dump(run, f, indent=1, default=str)
    print(json.dumps({k: v for k, v in run.items() if k not in ("skipped_hermes", "thread_database", "history", "record_shapes")}, indent=1, default=str)[:6000])
    print("[codex] history:", hist_summary)
    print("[codex] thread database:", {k: v for k, v in db.items() if k != "threads_without_rollout"})
    return events


if __name__ == "__main__":
    main()
