"""Reconstruct one real parallel-agent task end-to-end from corpus.duckdb.

Usage:
    cd v2
    uv run python build/reconstructParallelTask.py [parent_session_id]

When parent_session_id is omitted, selects the newest parent session in
corpus.duckdb that has child subagent sessions.

Measures every interval reconstructible from existing IDs today and explicitly
flags intervals that require the passive Rust live watcher.
"""
import argparse
import json
import os
import sys

import duckdb

HOME = os.path.expanduser("~")
DB = os.path.join(HOME, "data/aiCorpus/warehouse/corpus.duckdb")


def merge_intervals(spans):
    """Return union duration (seconds) of [(start_ts, end_ts), ...] so overlapping waits count once."""
    valid = sorted((a, b) for a, b in spans if a and b and b >= a)
    if not valid:
        return 0.0
    merged = [list(valid[0])]
    for a, b in valid[1:]:
        if a <= merged[-1][1]:
            if b > merged[-1][1]:
                merged[-1][1] = b
        else:
            merged.append([a, b])
    return sum((b - a).total_seconds() for a, b in merged)


def fmt_ts(ts):
    return ts.strftime("%Y-%m-%d %H:%M:%S.%f")[:-3] if ts else "N/A"


def fmt_s(sec):
    if sec is None:
        return "unmeasurable"
    if sec < 1.0:
        return f"{sec * 1000:.0f}ms"
    if sec < 60.0:
        return f"{sec:.2f}s"
    m, s = divmod(sec, 60.0)
    return f"{int(m)}m {s:05.2f}s"


def reconstruct(parent_id: str):
    con = duckdb.connect(DB, read_only=True)

    parent_rows = con.execute("""
        SELECT seq, ts_utc, role, kind, native_id, parent_native_id, model, cwd,
               json_extract_string(source_flags, '$.record') AS rec,
               json_extract_string(source_flags, '$.payload') AS pay,
               json_extract_string(source_flags, '$.tool') AS tool,
               json_extract_string(source_flags, '$.item') AS item,
               text, content_json
        FROM events
        WHERE product = 'codex' AND session_id = ?
        ORDER BY seq
    """, [parent_id]).fetchall()

    if not parent_rows:
        raise SystemExit(f"Parent session not found in corpus.duckdb: {parent_id}")

    p_start = parent_rows[0][1]
    p_end = parent_rows[-1][1]
    p_model = next((r[6] for r in parent_rows if r[6]), None)
    p_cwd = next((r[7] for r in parent_rows if r[7]), None)

    # Human turns & async question wait
    human_turns = con.execute("""
        SELECT e.seq, e.ts_utc, d.signal, d.rule, left(coalesce(d.text_typed, e.text, ''), 120)
        FROM events e
        JOIN human_decisions d ON d.event_id = e.event_id
        WHERE e.product = 'codex' AND e.session_id = ? AND d.author = 'darrell' AND d.copy_of IS NULL
        ORDER BY e.seq
    """, [parent_id]).fetchall()

    # Map spawn_agent calls and SubAgentActivity events
    spawns = {}       # agent_path -> {call_id, dispatch_ts, started_ts, ack_ts, child_id, model}
    interactions = [] # (seq, ts, call_id, child_id, agent_path)
    completions = []  # (seq, ts, child_id, agent_path)
    final_answers = []# (seq, ts, sender, text)
    tool_calls_by_id = {r[4]: r for r in parent_rows if r[3] == "tool_call" and r[4]}
    tool_results_by_parent = {}
    for r in parent_rows:
        if r[3] == "tool_result" and r[5]:
            tool_results_by_parent.setdefault(r[5], []).append(r)

    for r in parent_rows:
        seq, ts, role, kind, nid, pnid, model, cwd, rec, pay, tool, item, text, cj = r
        if item == "SubAgentActivity" and cj:
            obj = json.loads(cj)
            it = obj.get("item") or {}
            akind = it.get("kind")
            cid = it.get("agent_thread_id")
            apath = it.get("agent_path")
            if akind == "started":
                call = tool_calls_by_id.get(nid)
                ack = (tool_results_by_parent.get(nid) or [None])[0]
                spawns[cid] = {
                    "child_id": cid,
                    "agent_path": apath,
                    "model": it.get("model"),
                    "call_id": nid,
                    "dispatch_ts": call[1] if call else ts,
                    "started_ack_ts": ts,
                    "tool_result_ts": ack[1] if ack else None,
                }
            elif akind == "interacted":
                call = tool_calls_by_id.get(nid)
                interactions.append({
                    "seq": seq,
                    "ts": call[1] if call else ts,
                    "child_id": cid,
                    "agent_path": apath,
                    "call_id": nid,
                })
            elif akind == "completed":
                completions.append({
                    "seq": seq,
                    "ts": ts,
                    "child_id": cid,
                    "agent_path": apath,
                })
        elif rec == "response_item" and pay == "agent_message" and text and text.startswith("Message Type: FINAL_ANSWER"):
            sender = next((ln.split("Sender:", 1)[1].strip() for ln in text.splitlines() if ln.startswith("Sender:")), None)
            final_answers.append({"seq": seq, "ts": ts, "sender": sender, "text": text})

    # Inspect each child session's own waves (task_started -> task_complete)
    child_waves = []
    for cid, sp in sorted(spawns.items(), key=lambda kv: kv[1]["dispatch_ts"]):
        crows = con.execute("""
            SELECT seq, ts_utc, role, kind,
                   json_extract_string(source_flags, '$.payload') AS pay
            FROM events
            WHERE product = 'codex' AND session_id = ?
            ORDER BY seq
        """, [cid]).fetchall()
        starts = [(s, t) for s, t, r, k, pay in crows if pay == "task_started"]
        completes = [(s, t) for s, t, r, k, pay in crows if pay == "task_complete"]
        # Pair each child wave with dispatch, parent completion signal, parent injection, and parent first action
        c_interacts = [x for x in interactions if x["child_id"] == cid]
        c_finals = [x for x in final_answers if x["sender"] == sp["agent_path"]]

        for wave_idx, (cs_seq, cs_ts) in enumerate(starts):
            ce_seq, ce_ts = completes[wave_idx] if wave_idx < len(completes) else (crows[-1][0], crows[-1][1])
            first_tool = next((t for s, t, r, k, pay in crows if s > cs_seq and s < ce_seq and k == "tool_call"), None)
            if wave_idx == 0:
                dispatch_ts = sp["dispatch_ts"]
                trigger_kind = "spawn_agent"
            else:
                # Find the send_message interaction just before this wave's task_started
                prior = [x for x in c_interacts if x["ts"] <= cs_ts]
                dispatch_ts = prior[-1]["ts"] if prior else cs_ts
                trigger_kind = "send_message (follow-up wave)"

            # Matching parent FINAL_ANSWER injected after ce_ts
            fa = next((x for x in c_finals if x["ts"] >= ce_ts), None)
            # Parent's next tool_call or assistant message after FINAL_ANSWER injection
            first_use = None
            if fa:
                for pr in parent_rows:
                    if pr[0] > fa["seq"] and (
                        pr[3] == "tool_call"
                        or (pr[2] == "assistant" and pr[3] == "message" and pr[8] == "response_item")
                    ):
                        first_use = {
                            "seq": pr[0],
                            "ts": pr[1],
                            "kind": f"{pr[2]}/{pr[3]}" + (f"({pr[10]})" if pr[10] else ""),
                            "preview": (pr[12] or "")[:90].replace("\n", " "),
                        }
                        break

            # Did parent execute its OWN work during [dispatch_ts, ce_ts]?
            parent_tools_during = sum(
                1 for pr in parent_rows
                if pr[3] == "tool_call" and pr[1] and dispatch_ts < pr[1] < ce_ts
            )

            child_waves.append({
                "agent_path": sp["agent_path"],
                "child_id": cid,
                "model": sp["model"],
                "wave": wave_idx + 1,
                "trigger": trigger_kind,
                "dispatch_ts": dispatch_ts,
                "child_start_ts": cs_ts,
                "child_first_tool_ts": first_tool,
                "child_ready_ts": ce_ts,
                "parent_injected_ts": fa["ts"] if fa else None,
                "parent_first_use_ts": first_use["ts"] if first_use else None,
                "parent_first_use": first_use,
                "parent_tools_during": parent_tools_during,
                "startup_s": (cs_ts - dispatch_ts).total_seconds(),
                "first_tool_s": (first_tool - cs_ts).total_seconds() if first_tool else None,
                "exec_s": (ce_ts - cs_ts).total_seconds(),
                "delivery_s": (fa["ts"] - ce_ts).total_seconds() if fa else None,
                "first_use_after_delivery_s": (first_use["ts"] - fa["ts"]).total_seconds() if (fa and first_use) else None,
                "ready_to_first_use_s": (first_use["ts"] - ce_ts).total_seconds() if first_use else None,
            })

    # Async human question wait
    q_call = next((r for r in parent_rows if r[10] == "request_user_input_async"), None)
    q_reply = next((r for r in human_turns if r[2] == "dialogAnswer"), None)
    q_wait_s = (q_reply[1] - q_call[1]).total_seconds() if (q_call and q_reply) else None

    # Total vs deduplicated overlapping child compute intervals
    summed_child_s = sum(w["exec_s"] for w in child_waves)
    union_child_s = merge_intervals([(w["child_start_ts"], w["child_ready_ts"]) for w in child_waves])
    total_wall_s = (p_end - p_start).total_seconds()
    last_human_ts = human_turns[-1][1] if human_turns else None
    autonomous_tail_s = (p_end - last_human_ts).total_seconds() if last_human_ts else None

    # Check tool-call linkage rate inside this task (parent + all 4 children)
    all_ids = [parent_id] + list(spawns.keys())
    placeholders = ", ".join(["?"] * len(all_ids))
    link_stats = con.execute(f"""
        WITH res AS (
            SELECT session_id, native_id, parent_native_id
            FROM events
            WHERE product = 'codex' AND session_id IN ({placeholders})
              AND kind = 'tool_result'
              AND json_extract_string(source_flags, '$.record') = 'response_item'
        ),
        calls AS (
            SELECT DISTINCT session_id, native_id
            FROM events
            WHERE product = 'codex' AND session_id IN ({placeholders})
              AND kind = 'tool_call'
              AND json_extract_string(source_flags, '$.record') = 'response_item'
        )
        SELECT COUNT(*) AS total_res,
               COUNT(*) FILTER (WHERE EXISTS (
                   SELECT 1 FROM calls c WHERE c.session_id = res.session_id AND c.native_id = res.parent_native_id
               )) AS matched_res
        FROM res
    """, all_ids + all_ids).fetchone()

    print(f"=== PARALLEL-AGENT RECONSTRUCTION: {parent_id} ===")
    print(f"Parent model: {p_model} | CWD: {p_cwd}")
    print(f"Parent span : {fmt_ts(p_start)} .. {fmt_ts(p_end)} (wall clock: {fmt_s(total_wall_s)})")
    print(f"Children    : {len(spawns)} parallel threads, {len(child_waves)} total execution waves")
    print(f"Response-item tool_result -> tool_call linkage: {link_stats[1]}/{link_stats[0]} ({100*link_stats[1]/max(1,link_stats[0]):.1f}%)")
    print(f"Summed child execution time : {fmt_s(summed_child_s)}")
    print(f"Deduplicated child union    : {fmt_s(union_child_s)} (overlap savings: {fmt_s(summed_child_s - union_child_s)})")
    print(f"Async question round-trip   : {fmt_s(q_wait_s)} ({fmt_ts(q_call[1]) if q_call else 'N/A'} -> {fmt_ts(q_reply[1]) if q_reply else 'N/A'})")
    print(f"Autonomous tail after last human turn: {fmt_s(autonomous_tail_s)} ({fmt_ts(last_human_ts)} -> {fmt_ts(p_end)})")

    print("\n--- Human turns (canonical Darrell) ---")
    for seq, ts, sig, rule, preview in human_turns:
        print(f"  seq={seq:3d} {fmt_ts(ts)} [{sig}] {preview}")

    print("\n--- Per-wave child lifecycle (dispatch -> start -> ready -> parent delivery -> parent first use) ---")
    for w in child_waves:
        print(
            f"  {w['agent_path']:22s} w{w['wave']} ({w['model']:13s}) | "
            f"startup={fmt_s(w['startup_s']):>6s} | first_tool={fmt_s(w['first_tool_s']):>6s} | "
            f"exec={fmt_s(w['exec_s']):>9s} | ready->inject={fmt_s(w['delivery_s']):>6s} | "
            f"inject->use={fmt_s(w['first_use_after_delivery_s']):>6s} | "
            f"ready->use={fmt_s(w['ready_to_first_use_s']):>7s} | "
            f"parent_tools_during={w['parent_tools_during']:2d}"
        )
        if w["parent_first_use"]:
            print(f"      first_use: seq={w['parent_first_use']['seq']} {w['parent_first_use']['kind']} :: {w['parent_first_use']['preview']}")

    print("\n--- Unmeasurable gaps (requires passive Rust live watcher) ---")
    print("  1. Human notice vs decision time during async user-input waits (window focus and return latency).")
    print("  2. Human opportunity cost during autonomous tails after the last human turn.")
    print("  3. Post-completion unseen-result wait after the final assistant turn.")


def _latest_parallel_parent(db_path: str = DB) -> str | None:
    con = duckdb.connect(db_path, read_only=True)
    try:
        row = con.execute(
            """
            SELECT c.parent_session_id
            FROM sessions c
            JOIN sessions p
              ON p.product = 'codex' AND p.session_id = c.parent_session_id
            WHERE c.product = 'codex' AND c.parent_session_id IS NOT NULL
            GROUP BY c.parent_session_id
            ORDER BY max(c.last_ts) DESC NULLS LAST
            LIMIT 1
            """
        ).fetchone()
        return str(row[0]) if row and row[0] else None
    finally:
        con.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("parent_session_id", nargs="?", help="Codex parent session ID to reconstruct.")
    args = parser.parse_args()
    pid = args.parent_session_id or _latest_parallel_parent()
    if not pid:
        sys.exit("Usage: reconstructParallelTask.py <parent_session_id> (no Codex parallel parent session found in corpus.duckdb)")
    reconstruct(pid)
