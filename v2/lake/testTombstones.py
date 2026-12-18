"""Tests for memoryOs forget tombstone propagation across backup excludes and DuckDB rebuilds."""

import json
import sys
import tempfile
import unittest
from pathlib import Path

import duckdb

V2_ROOT = Path(__file__).resolve().parents[1]
if str(V2_ROOT) not in sys.path:
    sys.path.insert(0, str(V2_ROOT))

from lake import tombstones
from readers import common as reader_common


class TombstonePropagationTests(unittest.TestCase):
    def test_sync_and_duckdb_enforcement(self):
        with tempfile.TemporaryDirectory() as tmp:
            mdir = Path(tmp) / "manifest"
            mdir.mkdir(parents=True)
            (mdir / "manualExclusions.jsonl").write_text(
                "\n".join(
                    [
                        json.dumps({"session_id": "sess-forget-1", "reason": "user forget"}),
                        json.dumps({"path_pattern": "raw/*/macLive/secret.jsonl", "reason": "forget file"}),
                        json.dumps({"turn_key": "turn:deadbeef", "reason": "memoryOs forget"}),
                    ]
                )
                + "\n",
                encoding="utf-8",
            )

            reg = tombstones.sync_tombstones(manifest_dir=mdir, query_memory_os=False)
            self.assertEqual(reg["excludedSessionIds"], ["sess-forget-1"])
            self.assertEqual(reg["excludedPathPatterns"], ["raw/*/macLive/secret.jsonl"])
            self.assertEqual(reg["forgottenTurnKeys"], ["turn:deadbeef"])

            excludes = (mdir / "backupExcludes.txt").read_text(encoding="utf-8")
            self.assertIn("raw/*/macLive/secret.jsonl", excludes)

            con = duckdb.connect(":memory:")
            con.execute(
                """
                create table events (
                    event_id varchar,
                    session_id varchar,
                    lake_path varchar,
                    source_flags varchar
                )
                """
            )
            con.executemany(
                "insert into events values (?, ?, ?, ?)",
                [
                    ("e1", "sess-keep", "raw/20261206/macLive/keep.jsonl", "{}"),
                    ("e2", "sess-forget-1", "raw/20261206/macLive/a.jsonl", "{}"),
                    ("e3", "sess-keep-2", "raw/20261206/macLive/secret.jsonl", "{}"),
                    ("e4", "sess-keep-3", "raw/20261206/macLive/b.jsonl", '{"turnKey":"turn:deadbeef"}'),
                ],
            )
            res = tombstones.apply_tombstones_to_duckdb(con, manifest_dir=mdir, sync_first=False)
            self.assertEqual(res["removedRows"], 3)
            remaining = [r[0] for r in con.execute("select event_id from events").fetchall()]
            self.assertEqual(remaining, ["e1"])

    def test_path_exclusion_matches_real_events_lake_path_schema(self):
        """Regression test: path_pattern tombstones must query lake_path (real EVENT_FIELDS column)."""
        self.assertIn("lake_path", reader_common.NAMES)
        self.assertNotIn("source_path", reader_common.NAMES)

        with tempfile.TemporaryDirectory() as tmp:
            mdir = Path(tmp) / "manifest"
            mdir.mkdir(parents=True)
            (mdir / "manualExclusions.jsonl").write_text(
                json.dumps({"path_pattern": "raw/*/macLive/excluded_*.jsonl", "reason": "phase0 regression"})
                + "\n",
                encoding="utf-8",
            )
            tombstones.sync_tombstones(manifest_dir=mdir, query_memory_os=False)

            con = duckdb.connect(":memory:")
            # Construct table using the exact column names from readers/common.py
            col_defs = ", ".join(f'"{name}" varchar' for name in reader_common.NAMES)
            con.execute(f"create table events ({col_defs})")
            con.execute(
                "insert into events (event_id, session_id, lake_path, source_flags) values (?, ?, ?, ?)",
                ("ev-keep", "s-1", "raw/20261211/macLive/normal.jsonl", "{}"),
            )
            con.execute(
                "insert into events (event_id, session_id, lake_path, source_flags) values (?, ?, ?, ?)",
                ("ev-drop", "s-2", "raw/20261211/macLive/excluded_session.jsonl", "{}"),
            )

            res = tombstones.apply_tombstones_to_duckdb(con, manifest_dir=mdir, sync_first=False)
            self.assertEqual(res["removedRows"], 1)
            remaining = [r[0] for r in con.execute("select event_id from events").fetchall()]
            self.assertEqual(remaining, ["ev-keep"])

    def test_failed_memory_os_query_preserves_prior_exclusions_and_marks_stale(self):
        with tempfile.TemporaryDirectory() as tmp:
            mdir = Path(tmp) / "manifest"
            mdir.mkdir(parents=True)
            prior = {
                "schemaVersion": 1,
                "syncedAtUtc": "2026-12-11T00:00:00Z",
                "memoryOs": {"available": True, "counts": {}, "error": None},
                "forgottenTurnKeys": ["turn:keep-me-excluded"],
                "forgottenBackendIds": ["backend:keep-me"],
                "excludedSessionIds": [],
                "excludedEventIds": [],
                "excludedPathPatterns": [],
            }
            (mdir / "tombstones.json").write_text(json.dumps(prior), encoding="utf-8")

            reg = tombstones.sync_tombstones(
                manifest_dir=mdir,
                cli_path=Path(tmp) / "nonexistent-memory-cli",
                query_memory_os=True,
            )
            self.assertTrue(reg["stale"])
            self.assertFalse(reg["outboundReady"])
            self.assertTrue(reg["memoryOs"]["preservedPriorExclusions"])
            self.assertEqual(reg["forgottenTurnKeys"], ["turn:keep-me-excluded"])
            self.assertEqual(reg["forgottenBackendIds"], ["backend:keep-me"])


if __name__ == "__main__":
    unittest.main()
