"""Unit tests for backupLake.py SQLite online backups of human judgment stores."""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

V2_ROOT = Path(__file__).resolve().parent.parent
if str(V2_ROOT) not in sys.path:
    sys.path.insert(0, str(V2_ROOT))

from lake import backupLake  # noqa: E402


class TestBackupLakeJudgmentStores(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory(prefix="tf_backup_lake_test_")
        self.tmp = Path(self.tmp_dir.name)
        self.lake_dir = self.tmp / "lake"
        self.manifest_dir = self.lake_dir / "manifest"
        self.raw_dir = self.lake_dir / "raw" / "20261213_daily"
        self.live_dir = self.tmp / "live"
        self.warehouse_dir = self.tmp / "warehouse"
        for d in (self.manifest_dir, self.raw_dir, self.live_dir, self.warehouse_dir):
            d.mkdir(parents=True, exist_ok=True)
        (self.raw_dir / "sample.jsonl").write_text('{"ok":true}\n', encoding="utf-8")

        # Create active WAL-mode studioState.sqlite and inspectorNotes.sqlite with uncheckpointed WAL data!
        self.studio_db = self.warehouse_dir / "studioState.sqlite"
        self.notes_db = self.warehouse_dir / "inspectorNotes.sqlite"
        self.studio_con = sqlite3.connect(str(self.studio_db))
        self.studio_con.execute("PRAGMA journal_mode=WAL")
        self.studio_con.execute("CREATE TABLE pair_grades (id INTEGER PRIMARY KEY, verdict TEXT)")
        self.studio_con.execute("INSERT INTO pair_grades VALUES (1, 'dpo_pair')")
        self.studio_con.commit()

        self.notes_con = sqlite3.connect(str(self.notes_db))
        self.notes_con.execute("PRAGMA journal_mode=WAL")
        self.notes_con.execute("CREATE TABLE notes (id INTEGER PRIMARY KEY, body TEXT)")
        self.notes_con.execute("INSERT INTO notes VALUES (1, 'Keep verbatim reasoning intact')")
        self.notes_con.commit()

    def tearDown(self) -> None:
        self.studio_con.close()
        self.notes_con.close()
        self.tmp_dir.cleanup()

    def test_online_backup_captures_wal_judgment_stores_and_passes_to_restic(self) -> None:
        captured_args: list[list[str]] = []

        def fake_restic(args: list[str], repo: str, key_file: Path, capture: bool = True, check: bool = True):
            captured_args.append(list(args))
            stdout = json.dumps({
                "message_type": "summary",
                "snapshot_id": "snap-r3-test",
                "files_new": 3,
                "files_changed": 0,
                "files_unmodified": 0,
                "data_added": 4096,
                "total_bytes_processed": 8192,
                "total_duration": 0.1,
            })
            return subprocess.CompletedProcess(args=args, returncode=0, stdout=stdout, stderr="")

        key_file = self.tmp / "key.txt"
        with (
            mock.patch.object(backupLake, "LAKE_DIR", self.lake_dir),
            mock.patch.object(backupLake, "MANIFEST_DIR", self.manifest_dir),
            mock.patch.object(backupLake, "LIVE_DIR", self.live_dir),
            mock.patch.object(backupLake, "WAREHOUSE_DIR", self.warehouse_dir),
            mock.patch.object(backupLake, "_run_restic", side_effect=fake_restic),
        ):
            receipt = backupLake.cmd_backup("fg-backstage", "/tmp/repo", key_file, scope="latest")

        self.assertEqual(receipt["snapshotId"], "snap-r3-test")
        backed_names = {item["name"] for item in receipt["judgmentStoresBackedUp"]}
        self.assertEqual(backed_names, {"studioState.sqlite", "inspectorNotes.sqlite"})

        studio_bak = self.live_dir / "studioState.backup.sqlite"
        notes_bak = self.live_dir / "inspectorNotes.backup.sqlite"
        self.assertTrue(studio_bak.is_file())
        self.assertTrue(notes_bak.is_file())
        self.assertIn(str(studio_bak), captured_args[0])
        self.assertIn(str(notes_bak), captured_args[0])

        # Verify backed-up standalone SQLite files contain the WAL-committed rows and pass quick_check!
        for db_path, query, expected in (
            (studio_bak, "SELECT verdict FROM pair_grades WHERE id = 1", "dpo_pair"),
            (notes_bak, "SELECT body FROM notes WHERE id = 1", "Keep verbatim reasoning intact"),
        ):
            con = sqlite3.connect(str(db_path))
            try:
                self.assertEqual(con.execute("PRAGMA quick_check").fetchone()[0], "ok")
                self.assertEqual(con.execute(query).fetchone()[0], expected)
            finally:
                con.close()


if __name__ == "__main__":
    unittest.main()
