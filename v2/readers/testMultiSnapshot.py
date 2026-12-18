"""Tests for multi-snapshot source resolution and non-destructive EventWriter merges.

Run:
    cd /Users/example/projects/active/corpus-warehouse/v2
    uv run python -m unittest readers/testMultiSnapshot.py -v
"""
import os
import sys
import tempfile
import unittest
from datetime import datetime, timezone

import pyarrow.parquet as pq

READERS_DIR = os.path.dirname(os.path.abspath(__file__))
if READERS_DIR not in sys.path:
    sys.path.insert(0, READERS_DIR)

import common


def read_all_rows(events_dir, product):
    pdir = os.path.join(events_dir, f"product={product}")
    rows = []
    for fname in sorted(os.listdir(pdir)):
        if fname.endswith(".parquet") and not fname.startswith("."):
            tbl = pq.read_table(os.path.join(pdir, fname))
            rows.extend(tbl.to_pylist())
    return rows


def make_event(product, sid, seq, ts_iso, snap, text=None):
    return dict(
        event_id=common.eid(product, sid, seq),
        product=product,
        client="cli",
        host="mac",
        session_id=sid,
        is_subagent=False,
        seq=seq,
        on_main_path=True,
        ts_utc=common.to_ts(ts_iso),
        role="user" if seq % 2 == 1 else "assistant",
        kind="message",
        text=text or f"{sid}-msg-{seq}",
        lake_path=f"raw/{snap}/macLive/{product}/{sid}.jsonl",
        locator=f"line:{seq}",
    )


class TestMultiSnapshotResolution(unittest.TestCase):
    def test_snapshot_discovery_across_partial_december_snapshot(self):
        with tempfile.TemporaryDirectory() as td:
            raw_root = os.path.join(td, "lake/raw")
            # November full snapshot
            os.makedirs(os.path.join(raw_root, "20261110/gathered/exports"))
            os.makedirs(os.path.join(raw_root, "20261110/macLive"))
            open(os.path.join(raw_root, "20261110/gathered/exports/hist.json"), "w").close()
            open(os.path.join(raw_root, "20261110/macLive/codexState.sqlite"), "w").close()
            # November 12 account-export-only partial snapshot
            os.makedirs(os.path.join(raw_root, "20261112/exportArchives/openaiAccountExports"))
            open(os.path.join(raw_root, "20261112/exportArchives/openaiAccountExports/batch.zip"), "w").close()
            # December partial snapshot (macLive only)
            os.makedirs(os.path.join(raw_root, "20261206/macLive"))
            open(os.path.join(raw_root, "20261206/macLive/codexState.sqlite"), "w").close()
            # Incomplete partial folder and hidden file must be ignored
            os.makedirs(os.path.join(raw_root, "20261207.partial/macLive"))
            open(os.path.join(raw_root, ".DS_Store"), "w").close()

            snaps = common.list_snapshots(raw_root=raw_root)
            self.assertEqual(snaps, ["20261110", "20261112", "20261206"])

            # Historical gathered export is still resolved from 20261110 even when 20261206 exists
            hist_path = common.latest_snapshot_path("gathered/exports/hist.json", raw_root=raw_root)
            self.assertEqual(hist_path, os.path.join(raw_root, "20261110/gathered/exports/hist.json"))

            # State DB resolves to newest snapshot (20261206), while snapshot_paths returns both
            state_latest = common.latest_snapshot_path("macLive/codexState.sqlite", raw_root=raw_root)
            self.assertEqual(state_latest, os.path.join(raw_root, "20261206/macLive/codexState.sqlite"))
            all_states = common.snapshot_paths("macLive/codexState.sqlite", raw_root=raw_root)
            self.assertEqual(len(all_states), 2)

            # Glob finds export across snapshots
            zips = common.snapshot_globs("exportArchives/openaiAccountExports/*.zip", raw_root=raw_root)
            self.assertEqual(zips, [os.path.join(raw_root, "20261112/exportArchives/openaiAccountExports/batch.zip")])

            # Path parsing extracts snapshot and snapshot-relative prefix cleanly
            self.assertEqual(common.snapshot_of("raw/20261206/macLive/codexSessions/a.jsonl"), "20261206")
            self.assertEqual(common.rel_in_snapshot("raw/20261206/macLive/codexSessions/a.jsonl"),
                             "macLive/codexSessions/a.jsonl")
            self.assertEqual(common.rel_in_snapshot(state_latest, raw_root=raw_root), "macLive/codexState.sqlite")

    def test_event_writer_partial_december_retains_november_and_dedups_unchanged(self):
        with tempfile.TemporaryDirectory() as td:
            events_dir = os.path.join(td, "warehouse/events")

            # 1. Write November snapshot (4 sessions)
            w_nov = common.EventWriter("codex", events_dir=events_dir, batch=2)
            for seq in (1, 2, 3):
                w_nov.add(**make_event("codex", "sess-nov-only", seq, f"2026-11-08T10:00:0{seq}Z", "20261110"))
            for seq in (1, 2, 3, 4):
                w_nov.add(**make_event("codex", "sess-unchanged", seq, f"2026-11-09T11:00:0{seq}Z", "20261110"))
            for seq in (1, 2):
                w_nov.add(**make_event("codex", "sess-extended", seq, f"2026-11-10T12:00:0{seq}Z", "20261110"))
            for seq in (1, 2, 3, 4):
                w_nov.add(**make_event("codex", "sess-truncated", seq, f"2026-11-10T13:00:0{seq}Z", "20261110"))
            w_nov.close()

            # 2. Add partial December snapshot:
            #    - sess-nov-only is ABSENT (must be retained!)
            #    - sess-unchanged is IDENTICAL (must be counted ONCE, not duplicated!)
            #    - sess-extended grew from 2 -> 5 events (must have 5 events, 0 dupes!)
            #    - sess-truncated only has 2 events (fuller 4-event Nov history must be preserved!)
            #    - sess-dec-new is brand new (must be added!)
            w_dec = common.EventWriter("codex", events_dir=events_dir, batch=2)
            for seq in (1, 2, 3, 4):
                w_dec.add(**make_event("codex", "sess-unchanged", seq, f"2026-11-09T11:00:0{seq}Z", "20261206"))
            for seq in (1, 2, 3, 4, 5):
                ts = f"2026-11-10T12:00:0{seq}Z" if seq <= 2 else f"2026-12-05T12:00:0{seq}Z"
                w_dec.add(**make_event("codex", "sess-extended", seq, ts, "20261206"))
            for seq in (1, 2):
                w_dec.add(**make_event("codex", "sess-truncated", seq, f"2026-11-10T13:00:0{seq}Z", "20261206"))
            for seq in (1, 2, 3):
                w_dec.add(**make_event("codex", "sess-dec-new", seq, f"2026-12-06T15:00:0{seq}Z", "20261206"))
            w_dec.close()

            rows = read_all_rows(events_dir, "codex")
            event_ids = [r["event_id"] for r in rows]
            self.assertEqual(len(event_ids), len(set(event_ids)), "Duplicate event_ids found after partial merge")

            by_sid = {}
            for r in rows:
                by_sid.setdefault(r["session_id"], []).append(r)

            self.assertEqual(
                set(by_sid.keys()),
                {"sess-nov-only", "sess-unchanged", "sess-extended", "sess-truncated", "sess-dec-new"},
            )
            # November-only retained completely
            self.assertEqual(len(by_sid["sess-nov-only"]), 3)
            self.assertTrue(all("20261110" in r["lake_path"] for r in by_sid["sess-nov-only"]))
            # Unchanged session counted ONCE, updated to newer snapshot metadata
            self.assertEqual(len(by_sid["sess-unchanged"]), 4)
            self.assertTrue(all("20261206" in r["lake_path"] for r in by_sid["sess-unchanged"]))
            # Extended session now has all 5 events
            self.assertEqual(len(by_sid["sess-extended"]), 5)
            # Truncated partial copy did not shrink the 4-event November history
            self.assertEqual(len(by_sid["sess-truncated"]), 4)
            # New December session present
            self.assertEqual(len(by_sid["sess-dec-new"]), 3)
            self.assertEqual(len(rows), 3 + 4 + 5 + 4 + 3)

    def test_empty_partial_snapshot_and_midrun_crash_do_not_wipe_prior_parquet(self):
        with tempfile.TemporaryDirectory() as td:
            events_dir = os.path.join(td, "warehouse/events")
            w1 = common.EventWriter("claudeCode", events_dir=events_dir)
            w1.add(**make_event("claudeCode", "nov-sess", 1, "2026-11-05T09:00:00Z", "20261110"))
            w1.add(**make_event("claudeCode", "nov-sess", 2, "2026-11-05T09:00:10Z", "20261110"))
            w1.close()

            # Empty run (e.g., partial snapshot 20261112 has no claudeCode files)
            w_empty = common.EventWriter("claudeCode", events_dir=events_dir)
            w_empty.close()
            rows_after_empty = read_all_rows(events_dir, "claudeCode")
            self.assertEqual(len(rows_after_empty), 2)

            # Simulated crash after flush before close()
            w_crash = common.EventWriter("claudeCode", events_dir=events_dir, batch=1)
            w_crash.add(**make_event("claudeCode", "dec-crash", 1, "2026-12-06T09:00:00Z", "20261206"))
            # Intentionally do NOT call w_crash.close()
            rows_after_crash = read_all_rows(events_dir, "claudeCode")
            self.assertEqual(len(rows_after_crash), 2)
            self.assertEqual({r["session_id"] for r in rows_after_crash}, {"nov-sess"})

    def test_commit_product_batches_preserves_november_and_dedups_unchanged(self):
        with tempfile.TemporaryDirectory() as td:
            events_dir = os.path.join(td, "warehouse/events")

            # Batch run 1 (November): two worker batches
            stage1 = os.path.join(events_dir, "product=codex", ".stage-run-1")
            w0 = common.EventWriter("codex", name="codex-0000", stage_dir=stage1, preserve_history=False)
            w0.add(**make_event("codex", "nov-only", 1, "2026-11-01T10:00:00Z", "20261110"))
            w0.add(**make_event("codex", "nov-only", 2, "2026-11-01T10:00:05Z", "20261110"))
            w0.close()
            w1 = common.EventWriter("codex", name="codex-0001", stage_dir=stage1, preserve_history=False)
            w1.add(**make_event("codex", "unchanged", 1, "2026-11-02T10:00:00Z", "20261110"))
            w1.add(**make_event("codex", "unchanged", 2, "2026-11-02T10:00:05Z", "20261110"))
            w1.close()
            common.commit_product_batches("codex", stage1, events_dir=events_dir, preserve_history=True)

            # Batch run 2 (Partial December): only unchanged + dec-new in a single batch
            stage2 = os.path.join(events_dir, "product=codex", ".stage-run-2")
            wd = common.EventWriter("codex", name="codex-0000", stage_dir=stage2, preserve_history=False)
            wd.add(**make_event("codex", "unchanged", 1, "2026-11-02T10:00:00Z", "20261206"))
            wd.add(**make_event("codex", "unchanged", 2, "2026-11-02T10:00:05Z", "20261206"))
            wd.add(**make_event("codex", "dec-new", 1, "2026-12-06T12:00:00Z", "20261206"))
            wd.close()
            res = common.commit_product_batches("codex", stage2, events_dir=events_dir, preserve_history=True)

            self.assertEqual(res["preservedRows"], 2)
            rows = read_all_rows(events_dir, "codex")
            self.assertEqual(len(rows), 5)
            self.assertEqual(len({r["event_id"] for r in rows}), 5)
            counts = {}
            for r in rows:
                counts[r["session_id"]] = counts.get(r["session_id"], 0) + 1
            self.assertEqual(counts, {"nov-only": 2, "unchanged": 2, "dec-new": 1})

    def test_live_lake_lists_november_and_december_snapshots(self):
        snaps = common.list_snapshots()
        self.assertIn("20261110", snaps)
        self.assertIn("20261206", snaps)
        state_db = common.latest_snapshot_path("macLive/codexState.sqlite")
        self.assertIsNotNone(state_db)
        self.assertIn("/20261206/", state_db)
        kc_db = common.latest_snapshot_path("macTelemetry/knowledgeC.db")
        self.assertIsNotNone(kc_db)
        self.assertIn("/20261206/", kc_db)


if __name__ == "__main__":
    unittest.main()
