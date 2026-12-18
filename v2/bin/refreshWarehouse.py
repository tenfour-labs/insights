"""Read available local sessions into Parquet and rebuild the inspector database."""
from __future__ import annotations

import argparse
from contextlib import closing
from functools import lru_cache
import hashlib
import importlib
import json
import os
from pathlib import Path
import platform
import sqlite3
import subprocess
import sys
import tempfile

V2 = Path(__file__).resolve().parents[1]
READERS = V2 / "readers"
sys.path.insert(0, str(READERS))

# Each reader has its own input layout. Only probe completed snapshots.
# Entries are (paths inside a snapshot, live paths under HOME).
INPUTS = {
    "skydive": (
        ("macLive/skydiveTasks/*primary.sqlite3", "macTelemetry/skysightSegments"),
        ("Library/Application Support/com.openai.sky.dive/Tasks/*/primary.sqlite3",
         "Library/Group Containers/2DC432GLL2.com.openai.sky.CUAService/Library/Caches/ComputerUse/Skysight/segments"),
    ),
    "claudeCode": (
        ("*/claudeProjects", "*/claudeDesktopCodeSessions", "*/claudeDesktopLocalAgentSessions"),
        (".claude/projects", "Library/Application Support/Claude/claude-code-sessions",
         "Library/Application Support/Claude/local-agent-mode-sessions"),
    ),
    "claudeCodeHistory": (("*/claudeHistory.jsonl",), (".claude/history.jsonl",)),
    "codex": (("*/codexSessions", "*/codexArchivedSessions", "*/codexHistory.jsonl"),
              (".codex/sessions", ".codex/archived_sessions", ".codex/history.jsonl")),
    "antigravity": (
        ("*/antigravityBrain", "*/antigravityIdeBrain", "macLive/antigravity*Transcripts",
         "antigravityCli", "antigravityIde"),
        (".gemini/antigravity-cli/brain", ".gemini/antigravity/brain"),
    ),
    "geminiCli": (("macLive/geminiTmp", "macLive/geminiHistory"), (".gemini/tmp", ".gemini/history")),
    "hermes": (("*/hermesState.sqlite", "*/hermesSessions"), (".hermes/state.db", ".hermes/sessions")),
    "grokCli": (("*/grokSessions",), (".grok/sessions",)),
    "opencodeTranscripts": (("macLive/opencodeDb.sqlite", "archives/*/claude-transcripts/ses_*.jsonl"),
                            (".local/share/opencode/opencode.db", ".claude/transcripts/ses_*.jsonl")),
    "passthrough": (("macLive/passthroughJournals",),
                    ("data/aiCorpus/live/passthrough", "projects/active/*/.teamup/passthrough")),
    "teamup": (("macLive/teamupRuns", "teamup/runs"), (".teamup", "projects/active/*/.teamup")),
}


def configured(name, default):
    return Path(os.environ.get(name) or default).expanduser().absolute()


def has_input(name, snapshots, live):
    sealed, local = INPUTS[name]
    if any(next(snap.glob(pattern), None) for snap in snapshots for pattern in sealed):
        return True
    return live and any(next(Path.home().glob(pattern), None) for pattern in local)


def read_codex(reader, live):
    history = Path.home() / ".codex/history.jsonl"
    if live and history.is_file():
        snapshot_paths = reader.snapshot_paths

        def with_history(rel, **kwargs):
            paths = snapshot_paths(rel, **kwargs)
            if rel == "macLive/codexHistory.jsonl":
                paths.append(str(history))
            return paths

        reader.snapshot_paths = with_history
    # main() requires a rollout, but the terminal prompt history is independent.
    rollouts = reader.find_rollouts()
    if not rollouts:
        reader.read_history({}, {})
        return
    reader.find_rollouts = lambda: rollouts
    reader.main()


def read_opencode(reader, live):
    import common

    transcripts = Path.home() / ".claude/transcripts"
    archives = common.snapshot_globs("archives/*/claude-transcripts")
    if live and next(transcripts.glob("ses_*.jsonl"), None):
        reader.BASE = str(transcripts)
    elif archives:
        reader.BASE = archives[-1]

    # The reader expects at least one session and opens SQLite as immutable.
    # Give it a consistent copy if it has to fall back to a live WAL database.
    db = common.latest_snapshot_path("macLive/opencodeDb.sqlite")
    state = Path.home() / ".local/share/opencode/opencode.db"
    with tempfile.TemporaryDirectory() as tmp:
        if not db and live and state.is_file():
            db = str(Path(tmp) / "opencode.db")
            with (
                closing(sqlite3.connect(state.as_uri() + "?mode=ro", uri=True)) as src,
                closing(sqlite3.connect(db)) as dst,
            ):
                src.execute("select 1 from sqlite_master limit 1").fetchone()
                src.backup(dst)
            reader.latest_snapshot_path = lambda rel: db
            reader.lake_rel = lambda p: str(state) if p == db else source_path(p)
        if not next(Path(reader.BASE).glob("ses_*.jsonl"), None) and not Path(reader.TAR).exists():
            if not db:
                return
            with closing(sqlite3.connect(Path(db).as_uri() + "?mode=ro&immutable=1", uri=True)) as con:
                tables = {r[0] for r in con.execute("select name from sqlite_master where type='table'")}
                if not {"session_v2", "session_message"} <= tables:
                    return
                if not con.execute("select 1 from session_v2 limit 1").fetchone():
                    return
        reader.main()


def source_path(path, root=None):
    """Keep lake-relative paths and resolve live paths outside any temporary links."""
    base = Path(root or os.environ["AICORPUS_ROOT"]) / "lake"
    path = Path(path)
    if path.is_relative_to(base):
        return str(path.relative_to(base))
    return str(path.resolve())


def configure_reader_paths():
    """Keep filenames available to readers until they write event metadata."""
    import common

    homes = (Path.home(), Path.home().resolve())
    host = "mac" if platform.system() == "Darwin" else platform.system().lower()

    @lru_cache(maxsize=1024)
    def live_path(product, filename):
        path = Path(filename)
        for home in homes:
            if path.is_relative_to(home):
                return f"live/{product}/{path.relative_to(home)}"
        # Two external stores can have the same filename.
        parent = hashlib.sha256(os.fsencode(path.parent)).hexdigest()[:16]
        return f"live/{product}/{parent}/{path.name}"

    class RefreshEventWriter(common.EventWriter):
        def add(self, **row):
            filename = row.get("lake_path")
            if filename and os.path.isabs(filename):
                row["lake_path"] = live_path(row.get("product") or self.product, filename)
                row["host"] = row.get("host") or host
            super().add(**row)

    common.lake_rel = source_path
    common.EventWriter = RefreshEventWriter


def run_reader(name, live):
    """Run one reader in its own process so its imports, globals and exit code stay local."""
    import common

    configure_reader_paths()
    reader = importlib.import_module(name)
    if name == "skydive":
        summary = reader.run(include_live=live)
        gaps = summary.get("permissionGaps") or []
        if gaps:
            print("PERMISSION_GAPS_JSON:" + json.dumps(gaps, ensure_ascii=False), file=sys.stderr)
        return

    # These readers normally discover their inputs only inside snapshots.
    if live and name in ("claudeCode", "codex"):
        additional = [("live", str(Path.home() / p)) for p in INPUTS[name][1] if (Path.home() / p).is_dir()]
        reader.snapshot_roots = lambda: common.snapshot_roots() + additional
    if name == "codex":
        return read_codex(reader, live)
    if live and name == "hermes":
        state = Path.home() / ".hermes/state.db"
        if state.is_file():
            reader.DBS.append((str(state), "mac"))
            sealed_connect = reader.connect

            def connect(path):
                if path != str(state):
                    return sealed_connect(path)
                # Live databases can have committed changes in the WAL.
                db = sqlite3.connect(state.as_uri() + "?mode=ro", uri=True)
                db.row_factory = sqlite3.Row
                return db

            reader.connect = connect
        reader.ROUTING_JSON.append((str(state.parent / "sessions/sessions.json"), "mac"))
        reader.DUMP_GLOBS.extend(str(p) for p in (state.parent / "sessions").glob("request_dump_*.json"))
    if name == "opencodeTranscripts":
        return read_opencode(reader, live)
    if name in ("geminiCli", "grokCli"):
        reader.REPORTS = os.path.join(common.ROOT, "warehouse/reports")
    if name in ("teamup", "passthrough"):
        # Standalone full exports replace the partition. A partial refresh must
        # keep earlier sessions even if a live directory is empty today.
        def refresh_writer(product, *, preserve_history):
            return common.EventWriter(product, preserve_history=True)

        reader.EventWriter = refresh_writer
    reader.main()


def reader_env(work, lake, warehouse, live):
    # Existing readers use AICORPUS_ROOT/{lake,warehouse,live} and some probe HOME
    # at import time. Map independent directory overrides without moving any files.
    env = dict(os.environ)
    root = Path.home() / "data/aiCorpus"
    if not live or lake != root / "lake" or warehouse != root / "warehouse":
        (work / "lake").symlink_to(lake, target_is_directory=True)
        (work / "warehouse").symlink_to(warehouse, target_is_directory=True)
        if live:
            (work / "live").symlink_to(root / "live", target_is_directory=True)
        else:
            env["HOME"] = str(work)
        root = work
    env["AICORPUS_ROOT"] = str(root)
    return env


def partitions(warehouse):
    return [p for p in (warehouse / "events").glob("*/*.parquet") if not p.name.startswith(".")]


def refresh(args):
    root = Path.home() / "data/aiCorpus"
    lake = configured("TF_LAKE_DIR", root / "lake")
    warehouse = configured("TF_WAREHOUSE_DIR", root / "warehouse")
    db = configured("TF_WAREHOUSE_DB", warehouse / "corpus.duckdb")
    snapshots = [p for p in (lake / "raw").glob("*") if p.is_dir()
                 and not p.name.startswith(".") and not p.name.endswith(".partial")]
    readers = []
    for name in (["skydive"] if args.skydive_only else INPUTS):
        available = (READERS / f"{name}.py").is_file() and has_input(name, snapshots, args.live)
        readers.append({"name": name, "status": "planned" if available else "skipped", "events": 0})
    result = {"ok": True, "readers": readers, "database": str(db),
              "build": "skipped" if args.skip_build else "planned", "dryRun": args.dry_run}
    if args.dry_run:
        return result

    import pyarrow.parquet as pq

    warehouse.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=warehouse) as tmp:
        env = reader_env(Path(tmp), lake, warehouse, args.live)
        for item in readers:
            if item["status"] == "skipped":
                continue
            before = {p: p.stat().st_mtime_ns for p in partitions(warehouse)}
            command = [sys.executable, str(Path(__file__).resolve()), "--reader", item["name"]]
            if not args.live:
                command.append("--no-live")
            proc = subprocess.run(command, env=env, capture_output=True, text=True)
            if proc.returncode:
                error = (proc.stderr or proc.stdout).strip()
                item.update(status="failed", error=error or f"Reader exited {proc.returncode}")
                result["ok"] = False
                continue
            # Count rows in the partitions this reader committed, including retained history.
            rows = sum(pq.read_metadata(p).num_rows for p in partitions(warehouse)
                       if before.get(p) != p.stat().st_mtime_ns)
            item.update(status="ok", events=rows)
            reader_gaps = []
            for line in (proc.stderr or "").splitlines():
                if line.startswith("PERMISSION_GAPS_JSON:"):
                    try:
                        parsed_gaps = json.loads(line.split("PERMISSION_GAPS_JSON:", 1)[1])
                        if isinstance(parsed_gaps, list):
                            reader_gaps.extend(parsed_gaps)
                    except json.JSONDecodeError:
                        pass
            if reader_gaps:
                item["permissionGaps"] = reader_gaps
                result.setdefault("permissionGaps", []).extend(reader_gaps)

    if not partitions(warehouse):
        result.update(ok=False, build="skipped", error=(
            "No event Parquet files found. Run a task in Skydive or another supported agent, "
            "run bash v2/bin/dailyCapture.sh from the repository root, then run refreshWarehouse.py again."
        ))
    elif not args.skip_build:
        env = dict(os.environ, TF_LAKE_DIR=str(lake), TF_WAREHOUSE_DIR=str(warehouse), TF_WAREHOUSE_DB=str(db),
                   TF_WAREHOUSE_LIVE="1" if args.live and not args.skydive_only else "0")
        proc = subprocess.run([sys.executable, str(V2 / "build/buildWarehouse.py")],
                              env=env, capture_output=True, text=True)
        if proc.returncode:
            result.update(ok=False, build="failed", error=(proc.stderr or proc.stdout).strip())
        else:
            result["build"] = "ok"
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--skydive-only", action="store_true", help="Read only Skydive and Skysight.")
    parser.add_argument("--live", action=argparse.BooleanOptionalAction, default=True,
                        help="Include live data alongside snapshots (default).")
    parser.add_argument("--dry-run", action="store_true", help="List inputs and planned work without writing.")
    parser.add_argument("--skip-build", action="store_true", help="Write Parquet only.")
    parser.add_argument("--json", action="store_true", help="Print one JSON report.")
    parser.add_argument("--reader", choices=INPUTS, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.reader:
        run_reader(args.reader, args.live)
        return 0
    result = refresh(args)
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        for item in result["readers"]:
            print(f"{item['name']}: {item['status']}, {item['events']:,} events")
            if item.get("permissionGaps"):
                for gap in item["permissionGaps"]:
                    print(
                        f"Warning: {item['name']} skipped unreadable optional source "
                        f"{gap.get('source', 'unknown')} ({gap.get('path', '')}): {gap.get('error', '')}",
                        file=sys.stderr,
                    )
            if item.get("error"):
                print(item["error"], file=sys.stderr)
        print(f"Warehouse build: {result['build']} ({result['database']})")
        if result.get("error"):
            print(result["error"], file=sys.stderr)
    return 0 if result["ok"] else 1


if __name__ == "__mp_main__":
    # Claude and Codex start fresh Python interpreters for their worker pools.
    configure_reader_paths()
elif __name__ == "__main__":
    raise SystemExit(main())
