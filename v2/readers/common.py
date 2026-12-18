"""Shared pieces for every reader.

A reader turns one product's raw files (in the lake) into rows of the `events`
table. One row = one thing that happened in a conversation: a message, a tool
call, a tool result, a hidden system note. Readers keep everything. They never
decide what counts as "typed by Darrell"; that decision lives in one place,
build/humanRules.py, so it can be inspected and changed.

Column meanings are in EVENT_FIELDS below. docs/dataDictionary.md repeats them
in plain words.

Multi-snapshot safety (2026-12-06):
  - Readers can discover sources across all snapshots in `lake/raw/` using
    `list_snapshots`, `snapshot_paths`, `latest_snapshot_path`, and
    `snapshot_globs`, rather than binding only to one `AICORPUS_SNAPSHOT`.
  - `EventWriter` stages output in temporary files and never wipes prior
    Parquet files on startup. By default (`preserve_history=True`), closing a
    writer merges with existing Parquet files so partial snapshots retain
    earlier sessions and count unchanged sessions once with zero duplicate
    `event_id` rows.
"""
import glob, hashlib, json, os, shutil
from datetime import datetime, timezone

import pyarrow as pa
import pyarrow.parquet as pq

HOME = os.path.expanduser("~")
ROOT = os.environ.get("AICORPUS_ROOT", os.path.join(HOME, "data/aiCorpus"))
LAKE_RAW = os.path.join(ROOT, "lake/raw")
SNAPSHOT = os.environ.get("AICORPUS_SNAPSHOT", "20261110")
RAW = os.path.join(LAKE_RAW, SNAPSHOT)
EVENTS_DIR = os.path.join(ROOT, "warehouse/events")

EVENT_FIELDS = [
    ("event_id", pa.string()),          # stable id: hash of product + session + position
    ("product", pa.string()),           # chatgpt | claudeAi | claudeCode | cowork | codex | hermes | cursor | ...
    ("client", pa.string()),            # web | desktop | cli | ide | gateway | mobile, when the source says
    ("account", pa.string()),           # which login, when the source says
    ("host", pa.string()),              # mac | fgBackstage | windows | cloud | export
    ("session_id", pa.string()),        # the product's own conversation or session id
    ("session_title", pa.string()),
    ("parent_session_id", pa.string()), # session that spawned this one (subagent, fork)
    ("is_subagent", pa.bool_()),        # true when another agent, not a person, drives this session
    ("seq", pa.int32()),                # order of the event inside its session
    ("native_id", pa.string()),         # the product's own id for this event
    ("parent_native_id", pa.string()),  # the event this one replies to, when the source stores a tree
    ("on_main_path", pa.bool_()),       # false for a branch the user abandoned by editing or regenerating
    ("ts_utc", pa.timestamp("us", tz="UTC")),
    ("role", pa.string()),              # user | assistant | tool | system | meta, exactly as the source labels it
    ("kind", pa.string()),              # message | thinking | tool_call | tool_result | context_injection |
                                        # system_prompt | interrupt | compaction_summary | feedback | meta
    ("model", pa.string()),
    ("text", pa.large_string()),        # all text of the event, unmodified
    ("content_json", pa.large_string()),# original structured content when it is more than plain text
    ("attachments", pa.large_string()), # JSON list of files, images, audio attached to the event
    ("source_flags", pa.string()),      # JSON of flags the source itself set (voice, hidden, meta, sidechain ...)
    ("cwd", pa.string()),               # working folder, for coding agents
    ("git_branch", pa.string()),
    ("lake_path", pa.string()),         # raw file this row came from, relative to the lake folder
    ("locator", pa.string()),           # where inside that file: line number or JSON path
]
SCHEMA = pa.schema(EVENT_FIELDS)
NAMES = [n for n, _ in EVENT_FIELDS]


def eid(*parts):
    return hashlib.sha1("\x1f".join(str(p) for p in parts).encode()).hexdigest()[:24]


def to_ts(v):
    """Seconds, milliseconds, or an ISO string -> timezone-aware UTC datetime (or None)."""
    if v is None or v == "":
        return None
    try:
        if isinstance(v, (int, float)):
            if v > 1e14: v /= 1e6
            elif v > 1e11: v /= 1e3
            return datetime.fromtimestamp(v, tz=timezone.utc)
        s = str(v).strip().replace("Z", "+00:00")
        d = datetime.fromisoformat(s)
        return d.astimezone(timezone.utc) if d.tzinfo else d.replace(tzinfo=timezone.utc)
    except (ValueError, OSError, OverflowError):
        return None


def js(obj):
    if obj is None or obj == {} or obj == []:
        return None
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"), default=str)


def lake_rel(path, root=None):
    return os.path.relpath(path, os.path.join(root or ROOT, "lake"))


# ----------------------------------------------------------------------------- multi-snapshot helpers

def list_snapshots(raw_root=None, include_upto=None):
    """Return completed snapshot folder names in chronological order."""
    base = raw_root or LAKE_RAW
    if not os.path.isdir(base):
        return []
    cap = include_upto if include_upto is not None else os.environ.get("AICORPUS_MAX_SNAPSHOT")
    out = []
    for name in sorted(os.listdir(base)):
        if name.startswith(".") or name.endswith(".partial"):
            continue
        if cap and name > cap:
            continue
        if os.path.isdir(os.path.join(base, name)):
            out.append(name)
    return out


def snapshot_roots(raw_root=None, include_upto=None):
    """Return [(snapshot_name, snapshot_abs_path), ...] in chronological order."""
    base = raw_root or LAKE_RAW
    return [(s, os.path.join(base, s)) for s in list_snapshots(base, include_upto=include_upto)]


def snapshot_paths(rel_path, raw_root=None, newest_first=False, include_upto=None):
    """Return every existing `<raw_root>/<snap>/<rel_path>` across available snapshots."""
    roots = snapshot_roots(raw_root=raw_root, include_upto=include_upto)
    if newest_first:
        roots = list(reversed(roots))
    out = []
    for _, root in roots:
        p = os.path.join(root, rel_path)
        if os.path.exists(p):
            out.append(p)
    return out


def latest_snapshot_path(rel_path, raw_root=None, include_upto=None):
    """Return the newest snapshot's existing path for `rel_path`, or None if absent everywhere."""
    found = snapshot_paths(rel_path, raw_root=raw_root, newest_first=True, include_upto=include_upto)
    return found[0] if found else None


def snapshot_globs(pattern, raw_root=None, include_upto=None):
    """Expand a snapshot-relative glob pattern across every available snapshot."""
    out = []
    for _, root in snapshot_roots(raw_root=raw_root, include_upto=include_upto):
        out.extend(sorted(glob.glob(os.path.join(root, pattern), recursive=True)))
    return out


def snapshot_of(path, raw_root=None):
    """Extract the snapshot folder name from a lake_path (`raw/<snap>/...`) or absolute lake path."""
    if not path:
        return ""
    norm = str(path).replace("\\", "/")
    if norm.startswith("raw/"):
        parts = norm.split("/")
        return parts[1] if len(parts) >= 2 else ""
    base = os.path.abspath(raw_root or LAKE_RAW).replace("\\", "/").rstrip("/") + "/"
    abs_p = os.path.abspath(norm).replace("\\", "/") if os.path.isabs(norm) else ""
    if abs_p.startswith(base):
        rest = abs_p[len(base):]
        return rest.split("/", 1)[0]
    if norm.startswith("../"):
        parts = norm.split("/")
        if len(parts) >= 2 and parts[1] and parts[1] != "..":
            return parts[1]
    return ""


def rel_in_snapshot(path, raw_root=None):
    """Strip `raw/<snap>/` (or `<raw_root>/<snap>/` or `../<snap>/`) to get the path within its snapshot."""
    if not path:
        return ""
    norm = str(path).replace("\\", "/")
    if norm.startswith("raw/"):
        parts = norm.split("/", 2)
        return parts[2] if len(parts) == 3 else ""
    base = os.path.abspath(raw_root or LAKE_RAW).replace("\\", "/").rstrip("/") + "/"
    if os.path.isabs(norm):
        abs_p = os.path.abspath(norm).replace("\\", "/")
        if abs_p.startswith(base):
            rest = abs_p[len(base):]
            parts = rest.split("/", 1)
            return parts[1] if len(parts) == 2 else ""
    if norm.startswith("../"):
        parts = norm.split("/", 2)
        if len(parts) == 3:
            return parts[2]
    return norm


# ----------------------------------------------------------------------------- Parquet merge & commit helpers

def _ts_key(ts_val):
    if ts_val is None:
        return -1
    if isinstance(ts_val, datetime):
        return int(ts_val.timestamp() * 1_000_000)
    return int(ts_val)


def _scan_meta(paths):
    """Scan lightweight metadata columns from Parquet files.

    Returns:
      - session_stats: {sid: [count, max_ts_us, max_snap]}
      - event_best: {event_id: (snap, file_idx, row_idx)}
      - file_meta: list of (eids, sids, snaps) per file
    """
    session_stats = {}
    event_best = {}
    file_meta = []
    seen_events = set()
    for fi, p in enumerate(paths):
        tbl = pq.read_table(p, columns=["event_id", "session_id", "ts_utc", "lake_path"])
        eids = tbl["event_id"].to_pylist()
        sids = tbl["session_id"].to_pylist()
        tss = tbl["ts_utc"].to_pylist()
        lps = tbl["lake_path"].to_pylist()
        snaps = [snapshot_of(lp) for lp in lps]
        file_meta.append((eids, sids, snaps))
        for ri, (ev_id, sid, ts_v, snap) in enumerate(zip(eids, sids, tss, snaps)):
            prev = event_best.get(ev_id)
            if prev is None or (snap, fi, ri) >= prev:
                event_best[ev_id] = (snap, fi, ri)
            if sid is not None:
                # Count distinct event_ids per session across all files so duplicates never inflate size.
                if ev_id in seen_events:
                    continue
                seen_events.add(ev_id)
                t_us = _ts_key(ts_v)
                cur = session_stats.get(sid)
                if cur is None:
                    session_stats[sid] = [1, t_us, snap]
                else:
                    cur[0] += 1
                    if t_us > cur[1]:
                        cur[1] = t_us
                    if snap > cur[2]:
                        cur[2] = snap
    return session_stats, event_best, file_meta


def _new_session_wins(prior_stat, new_stat):
    """Choose whether the new snapshot's copy of a session replaces the prior copy."""
    p_cnt, p_ts, p_snap = prior_stat
    n_cnt, n_ts, n_snap = new_stat
    if n_cnt > p_cnt:
        return True
    if n_cnt == p_cnt:
        return (n_ts, n_snap) >= (p_ts, p_snap)
    return False


def _write_chunked(tables, out_dir, commit_prefix, batch_size):
    """Write a sequence of filtered PyArrow tables into commit_prefix-NNNN.parquet files."""
    written_paths = []
    buf_tables = []
    buf_rows = 0
    total = 0

    def flush_buf():
        nonlocal buf_tables, buf_rows, total
        if not buf_tables:
            return
        merged = pa.concat_tables(buf_tables, promote_options="default") if len(buf_tables) > 1 else buf_tables[0]
        if merged.schema != SCHEMA:
            merged = merged.cast(SCHEMA)
        out_path = os.path.join(out_dir, f"{commit_prefix}{len(written_paths):04d}.parquet")
        pq.write_table(merged, out_path, compression="zstd", compression_level=6, row_group_size=5000)
        written_paths.append(out_path)
        total += merged.num_rows
        buf_tables = []
        buf_rows = 0

    for tbl in tables:
        if tbl.num_rows == 0:
            continue
        offset = 0
        while offset < tbl.num_rows:
            need = max(1, batch_size - buf_rows)
            piece = tbl.slice(offset, need)
            buf_tables.append(piece)
            buf_rows += piece.num_rows
            offset += piece.num_rows
            if buf_rows >= batch_size:
                flush_buf()
    flush_buf()
    return written_paths, total


def _merge_and_commit(target_dir, prefix, prior_files, staged_files, batch_size=20000, preserve_history=True):
    """Atomically commit staged Parquet files, optionally preserving prior history and deduplicating."""
    pid = os.getpid()
    commit_prefix = f".commit-{prefix}-{pid}-"

    if not staged_files:
        if preserve_history:
            return 0, len(prior_files)
        for p in prior_files:
            if os.path.exists(p):
                os.remove(p)
        return 0, 0

    new_stats, new_best, new_meta = _scan_meta(staged_files)

    if not preserve_history or not prior_files:
        # Fast path when no prior files need merging and staged rows have no duplicate event_ids.
        total_staged_rows = sum(len(m[0]) for m in new_meta)
        if total_staged_rows == len(new_best):
            committed = []
            for i, sp in enumerate(staged_files):
                dst = os.path.join(target_dir, f"{prefix}-{i:04d}.parquet")
                os.replace(sp, dst)
                committed.append(dst)
            for old_p in prior_files:
                if old_p not in committed and os.path.exists(old_p):
                    os.remove(old_p)
            return total_staged_rows, len(committed)

        # Deduplicate intra-run duplicates (prefer newest snapshot / latest occurrence).
        def iter_dedup_staged():
            emitted = set()
            for fi, sp in enumerate(staged_files):
                eids, _, snaps = new_meta[fi]
                mask = []
                for ri, (ev_id, snap) in enumerate(zip(eids, snaps)):
                    keep = (new_best.get(ev_id) == (snap, fi, ri)) and (ev_id not in emitted)
                    if keep:
                        emitted.add(ev_id)
                    mask.append(keep)
                if any(mask):
                    tbl = pq.read_table(sp)
                    yield tbl.filter(pa.array(mask, type=pa.bool_()))

        commit_files, total = _write_chunked(iter_dedup_staged(), target_dir, commit_prefix, batch_size)
    else:
        prior_stats, prior_best, prior_meta = _scan_meta(prior_files)
        prior_wins = set()
        new_wins = set()
        for sid in set(prior_stats) & set(new_stats):
            if _new_session_wins(prior_stats[sid], new_stats[sid]):
                new_wins.add(sid)
            else:
                prior_wins.add(sid)
        prior_only = set(prior_stats) - set(new_stats)

        def iter_merged():
            emitted = set()
            # 1. Retain prior-only sessions and prior-winning sessions (and null-session prior rows not replaced).
            for fi, pp in enumerate(prior_files):
                eids, sids, snaps = prior_meta[fi]
                mask = []
                for ri, (ev_id, sid, snap) in enumerate(zip(eids, sids, snaps)):
                    if prior_best.get(ev_id) != (snap, fi, ri) or ev_id in emitted:
                        mask.append(False)
                        continue
                    if sid is None:
                        keep = ev_id not in new_best
                    else:
                        keep = (sid in prior_only) or (sid in prior_wins)
                    if keep:
                        emitted.add(ev_id)
                    mask.append(keep)
                if any(mask):
                    tbl = pq.read_table(pp)
                    yield tbl.filter(pa.array(mask, type=pa.bool_()))

            # 2. Emit new-only sessions, new-winning sessions, and any strictly unseen event_ids from partial copies.
            for fi, sp in enumerate(staged_files):
                eids, sids, snaps = new_meta[fi]
                mask = []
                for ri, (ev_id, sid, snap) in enumerate(zip(eids, sids, snaps)):
                    if new_best.get(ev_id) != (snap, fi, ri) or ev_id in emitted:
                        mask.append(False)
                        continue
                    if sid is None:
                        keep = True
                    elif sid in prior_wins:
                        # Keep fuller prior session, plus any genuinely unseen event_ids from the partial copy.
                        keep = ev_id not in emitted
                    else:
                        keep = True
                    if keep:
                        emitted.add(ev_id)
                    mask.append(keep)
                if any(mask):
                    tbl = pq.read_table(sp)
                    yield tbl.filter(pa.array(mask, type=pa.bool_()))

        commit_files, total = _write_chunked(iter_merged(), target_dir, commit_prefix, batch_size)

    # Atomically swap committed files into final `<prefix>-NNNN.parquet` slots.
    final_paths = []
    for i, cp in enumerate(commit_files):
        dst = os.path.join(target_dir, f"{prefix}-{i:04d}.parquet")
        os.replace(cp, dst)
        final_paths.append(dst)
    for old_p in prior_files:
        if old_p not in final_paths and os.path.exists(old_p):
            os.remove(old_p)
    for sp in staged_files:
        if os.path.exists(sp):
            os.remove(sp)
    return total, len(final_paths)


def commit_product_batches(product, stage_dir, events_dir=None, prefix=None, preserve_history=True):
    """Atomically commit a multi-batch reader's staged Parquet files for `product`.

    Preserves any historical sessions that exist in live Parquet files under
    `events_dir/product=<product>` but were absent (or truncated) in `stage_dir`,
    and never deletes prior live Parquet files until staging is complete.
    """
    target_dir = os.path.join(events_dir or EVENTS_DIR, f"product={product}")
    os.makedirs(target_dir, exist_ok=True)
    staged_files = sorted(
        os.path.join(stage_dir, f) for f in os.listdir(stage_dir) if f.endswith(".parquet") and not f.startswith(".")
    )
    prior_files = sorted(
        os.path.join(target_dir, f)
        for f in os.listdir(target_dir)
        if f.endswith(".parquet") and not f.startswith(".") and (prefix is None or f.startswith(prefix))
    )
    if not staged_files:
        if preserve_history:
            return {"preservedFiles": len(prior_files), "committedFiles": 0, "preservedRows": 0}
        for p in prior_files:
            os.remove(p)
        return {"preservedFiles": 0, "committedFiles": 0, "preservedRows": 0}

    preserved_files = []
    preserved_rows = 0
    if preserve_history and prior_files:
        prior_stats, prior_best, prior_meta = _scan_meta(prior_files)
        new_stats, new_best, _ = _scan_meta(staged_files)
        prior_only = set(prior_stats) - set(new_stats)
        prior_wins = {
            sid for sid in (set(prior_stats) & set(new_stats))
            if not _new_session_wins(prior_stats[sid], new_stats[sid])
        }
        has_null_only = any(
            sid is None and ev_id not in new_best
            for eids, sids, _ in prior_meta
            for ev_id, sid in zip(eids, sids)
        )
        if prior_only or prior_wins or has_null_only:
            # Drop prior-winning sessions from staged files so unchanged/fuller sessions are never doubled.
            if prior_wins:
                kept_staged = []
                for sp in staged_files:
                    tbl = pq.read_table(sp)
                    sids = tbl["session_id"].to_pylist()
                    eids = tbl["event_id"].to_pylist()
                    mask = [
                        (sid not in prior_wins) or (ev_id not in prior_best)
                        for sid, ev_id in zip(sids, eids)
                    ]
                    if all(mask):
                        kept_staged.append(sp)
                    elif any(mask):
                        pq.write_table(tbl.filter(pa.array(mask, type=pa.bool_())), sp,
                                       compression="zstd", compression_level=6, row_group_size=5000)
                        kept_staged.append(sp)
                    else:
                        os.remove(sp)
                staged_files = kept_staged

            def iter_preserved():
                emitted = set()
                for fi, pp in enumerate(prior_files):
                    eids, sids, snaps = prior_meta[fi]
                    mask = []
                    for ri, (ev_id, sid, snap) in enumerate(zip(eids, sids, snaps)):
                        if prior_best.get(ev_id) != (snap, fi, ri) or ev_id in emitted:
                            mask.append(False)
                            continue
                        keep = (ev_id not in new_best) if sid is None else ((sid in prior_only) or (sid in prior_wins))
                        if keep:
                            emitted.add(ev_id)
                        mask.append(keep)
                    if any(mask):
                        tbl = pq.read_table(pp)
                        yield tbl.filter(pa.array(mask, type=pa.bool_()))

            pres_prefix = f".commit-{(prefix or product).rstrip('-')}-preserved-{os.getpid()}-"
            preserved_files, preserved_rows = _write_chunked(iter_preserved(), target_dir, pres_prefix, 20000)

    # Atomically move staged batch files into target_dir and remove superseded prior files.
    final_names = set()
    committed_count = 0
    for sp in staged_files:
        fname = os.path.basename(sp)
        dst = os.path.join(target_dir, fname)
        os.replace(sp, dst)
        final_names.add(fname)
        committed_count += 1
    base_tag = (prefix or product).rstrip("-")
    for i, pf in enumerate(preserved_files):
        fname = f"{base_tag}-preserved-{i:04d}.parquet"
        dst = os.path.join(target_dir, fname)
        os.replace(pf, dst)
        final_names.add(fname)
    for old_p in prior_files:
        if os.path.basename(old_p) not in final_names and os.path.exists(old_p):
            os.remove(old_p)
    shutil.rmtree(stage_dir, ignore_errors=True)
    return {
        "committedFiles": committed_count,
        "preservedFiles": len(preserved_files),
        "preservedRows": preserved_rows,
    }


class EventWriter:
    """Buffers rows and writes them safely to warehouse/events/product=<p>/<name>-NNNN.parquet.

    Never deletes prior Parquet files in `__init__`. By default (`preserve_history=True`),
    `close()` merges newly staged rows with prior `<name>-*.parquet` files so running on a
    partial snapshot retains earlier sessions and counts unchanged sessions once.
    """

    def __init__(self, product, name=None, batch=20000, events_dir=None, preserve_history=True, stage_dir=None):
        self.dir = stage_dir or os.path.join(events_dir or EVENTS_DIR, f"product={product}")
        os.makedirs(self.dir, exist_ok=True)
        self.name, self.product, self.batch = name or product, product, batch
        self.preserve_history = preserve_history
        self._stage_prefix = f".stage-{self.name}-{os.getpid()}-"
        self._staged_files = []
        self.rows, self.part, self.total, self.chars = [], 0, 0, 0
        self.new_total = 0
        # Marker file: tells buildWarehouse.py that this folder is half-written right now.
        self.marker = os.path.join(self.dir, f".writing-{self.name}")
        open(self.marker, "w").close()

    def add(self, **row):
        row.setdefault("product", self.product)
        unknown = set(row) - set(NAMES)
        if unknown:
            raise KeyError(f"unknown event columns: {unknown}")
        self.rows.append(row)
        self.chars += len(row.get("text") or "") + len(row.get("content_json") or "")
        if len(self.rows) >= self.batch or self.chars > 200_000_000:   # cap memory on huge tool outputs
            self.flush()

    def flush(self):
        if not self.rows:
            return
        cols = {n: [r.get(n) for r in self.rows] for n in NAMES}
        table = pa.table(cols, schema=SCHEMA)
        path = os.path.join(self.dir, f"{self._stage_prefix}{len(self._staged_files):04d}.parquet")
        pq.write_table(table, path, compression="zstd", compression_level=6, row_group_size=5000)
        self._staged_files.append(path)
        self.new_total += len(self.rows)
        self.total += len(self.rows)
        self.part += 1
        self.rows = []
        self.chars = 0

    def close(self):
        self.flush()
        prior_files = sorted(
            os.path.join(self.dir, f)
            for f in os.listdir(self.dir)
            if f.startswith(self.name + "-") and f.endswith(".parquet")
        )
        try:
            final_total, final_parts = _merge_and_commit(
                self.dir,
                self.name,
                prior_files,
                self._staged_files,
                batch_size=self.batch,
                preserve_history=self.preserve_history,
            )
            self.total = final_total if self._staged_files else 0
            self.part = final_parts
        finally:
            if os.path.exists(self.marker):
                os.remove(self.marker)
        if not self._staged_files and prior_files and self.preserve_history:
            print(f"[{self.name}] 0 new events; preserved {len(prior_files)} existing files in {self.dir}")
        else:
            print(f"[{self.name}] wrote {self.total} events in {self.part} files -> {self.dir}")
        return self.total
