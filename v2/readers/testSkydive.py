"""Unit & trace-integrity round-trip tests for v2/readers/skydive.py and humanRules Skydive rules."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

V2_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(V2_ROOT / "readers"))
sys.path.insert(0, str(V2_ROOT / "build"))

import humanRules  # noqa: E402
import skydive  # noqa: E402


def _create_fixture_skydive_db(db_path: Path) -> str:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(db_path))
    con.execute("PRAGMA journal_mode=WAL")
    con.executescript(
        """
        CREATE TABLE tasks (id INTEGER PRIMARY KEY, record BLOB NOT NULL, wire_bytes INTEGER NOT NULL DEFAULT 0);
        CREATE TABLE history_items (
            id TEXT PRIMARY KEY NOT NULL, kind TEXT NOT NULL, created REAL NOT NULL,
            expires_at REAL NOT NULL, revision INTEGER NOT NULL, record BLOB NOT NULL
        );
        CREATE TABLE files (
            id TEXT PRIMARY KEY NOT NULL, owner_task_id INTEGER, revision INTEGER NOT NULL,
            ciphertext TEXT NOT NULL, wire_bytes INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE file_task_refs (file_id TEXT NOT NULL, task_id INTEGER NOT NULL, PRIMARY KEY(file_id, task_id));
        CREATE TABLE file_item_refs (file_id TEXT NOT NULL, item_id TEXT NOT NULL, PRIMARY KEY(file_id, item_id));
        CREATE TABLE history_session (
            singleton INTEGER PRIMARY KEY, number INTEGER, id TEXT, confirmed INTEGER,
            activity REAL, writer_pid INTEGER, writer_process TEXT
        );
        CREATE TABLE rtc_reservation (singleton INTEGER PRIMARY KEY, id TEXT, pid INTEGER, encrypted BLOB);
        CREATE TABLE state (
            singleton INTEGER PRIMARY KEY, revision INTEGER, last_update_id TEXT,
            last_digest BLOB, writer_epoch TEXT, next_task_id INTEGER
        );
        """
    )
    t1 = {"id": 1, "title": "Visible typed task", "request": "Check latency", "source": "typed", "state": "done", "hidden": False, "created": 1797285560.0}
    t2 = {"id": 2, "title": "", "request": "Hidden spoken summary", "source": "spoken_summary", "state": "done", "hidden": True, "created": 1797285600.0}
    con.execute("INSERT INTO tasks VALUES (1, ?, 120)", (json.dumps(t1).encode("utf-8"),))
    con.execute("INSERT INTO tasks VALUES (2, ?, 140)", (json.dumps(t2).encode("utf-8"),))

    cipher_sample = "AQAA" + ("Z" * 180)
    # 1. Multi-task sealed reasoning item (7d TTL)
    h1 = {"id": "h-multi", "kind": "reasoning", "created": 1797285561.0, "expires_at": 1797285561.0 + 168 * 3600, "revision": 1, "task_ids": [1, 2], "ciphertext": cipher_sample}
    # 2. Unlinked sealed command item (empty task_ids)
    h2 = {"id": "h-unlinked", "kind": "command", "created": 1797285565.0, "expires_at": 1797285565.0 + 168 * 3600, "revision": 1, "task_ids": [], "ciphertext": "AQAAcmd999"}
    # 3. Plaintext user_text item (30d TTL, no ciphertext)
    h3 = {"id": "h-plain", "kind": "user_text", "created": 1797285570.0, "expires_at": 1797285570.0 + 720 * 3600, "revision": 1, "task_ids": [1], "text": "typed directly by user"}
    for h in (h1, h2, h3):
        con.execute(
            "INSERT INTO history_items VALUES (?, ?, ?, ?, ?, ?)",
            (h["id"], h["kind"], h["created"], h["expires_at"], h["revision"], json.dumps(h).encode("utf-8")),
        )

    # 2 files: 1 referenced, 1 unreferenced (both must survive!)
    con.execute("INSERT INTO files VALUES ('f-ref', 1, 1, 'AQAAfile1', 42)")
    con.execute("INSERT INTO files VALUES ('f-orphan', NULL, 1, 'AQAAfile2', 99)")
    con.execute("INSERT INTO file_task_refs VALUES ('f-ref', 1)")
    con.execute("INSERT INTO history_session VALUES (1, 1, 'sess-1', 1, 1797285600.0, 12345, 'proc-1')")
    con.execute("INSERT INTO rtc_reservation VALUES (1, 'rtc-1', 12345, ?)", (b"\x01\x02\x03\x04",))
    con.execute("INSERT INTO state VALUES (1, 5, 'upd-1', ?, 'epoch-1', 3)", (b"\xaa\xbb",))
    con.commit()
    con.close()
    return cipher_sample


class TestSkydiveReader(unittest.TestCase):
    def test_primary_db_lossless_verbatim_ciphertext_and_relationships(self) -> None:
        with tempfile.TemporaryDirectory(prefix="skydiveReaderTest_") as td:
            db_path = Path(td) / "Tasks" / "abcdef0123456789abcdef0123456789" / "primary.sqlite3"
            cipher_sample = _create_fixture_skydive_db(db_path)

            res = skydive.read_skydive_primary_db(db_path, is_sealed_snapshot=False)
            st = res["stats"]
            self.assertEqual(st["tasks"], 2)
            self.assertEqual(st["hiddenTasks"], 1)
            self.assertEqual(st["visibleTasks"], 1)
            self.assertEqual(st["historyItems"], 3)
            self.assertEqual(st["sealedHistoryItems"], 2)
            self.assertEqual(st["plaintextHistoryItems"], 1)
            self.assertEqual(st["multiTaskHistoryItems"], 1)
            self.assertEqual(st["unlinkedHistoryItems"], 1)
            self.assertEqual(st["historyTaskLinks"], 3)
            self.assertEqual(st["files"], 2)
            self.assertEqual(st["unreferencedFiles"], 1)

            # Verify multi-task reasoning record stored ONCE with verbatim ciphertext + exact SHA-256
            h_multi = [e for e in res["events"] if e["native_id"] == "h-multi"]
            self.assertEqual(len(h_multi), 1)
            cj = json.loads(h_multi[0]["content_json"])
            self.assertEqual(cj["ciphertext"], cipher_sample)
            self.assertEqual(cj["ciphertextSha256"], hashlib.sha256(cipher_sample.encode("utf-8")).hexdigest())
            self.assertEqual(cj["taskIds"], [1, 2])
            self.assertEqual(cj["ttlHours"], 168.0)

            # Verify plaintext user_text preserved with 30d TTL
            h_plain = [e for e in res["events"] if e["native_id"] == "h-plain"][0]
            self.assertEqual(h_plain["text"], "typed directly by user")
            self.assertEqual(json.loads(h_plain["content_json"])["ttlHours"], 720.0)

            # Verify unreferenced file survived with verbatim ciphertext
            orphan_file = [e for e in res["events"] if e["native_id"] == "file:f-orphan"][0]
            self.assertEqual(json.loads(orphan_file["content_json"])["ciphertext"], "AQAAfile2")

    def test_skysight_colliding_native_ids_survive_and_suppressions_recorded(self) -> None:
        with tempfile.TemporaryDirectory(prefix="skysightTest_") as td:
            seg = Path(td) / "2026-12-14T23-20-00Z"
            seg.mkdir(parents=True)
            (seg / "metadata.json").write_text(
                json.dumps({"id": seg.name, "startedAt": "2026-12-14T23:20:00Z", "eventCount": 3, "suppressedEventCount": 9}),
                encoding="utf-8",
            )
            # Three lines with IDENTICAL native event id=1 (collision stress test!)
            lines = [
                json.dumps({"id": 1, "kind": "mouse.click", "timestamp": "2026-12-14T23:20:01Z", "app": {"name": "Chrome", "bundleIdentifier": "com.google.Chrome"}}),
                json.dumps({"id": 1, "kind": "mouse.click", "timestamp": "2026-12-14T23:20:02Z", "app": {"name": "Chrome", "bundleIdentifier": "com.google.Chrome"}}),
                json.dumps({"id": 1, "kind": "window.changed", "timestamp": "2026-12-14T23:20:03Z", "app": {"name": "Finder", "bundleIdentifier": "com.apple.finder"}}),
            ]
            (seg / "events.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")

            res = skydive.read_skysight_segments_dir(Path(td))
            self.assertEqual(res["stats"]["events"], 3)
            self.assertEqual(res["stats"]["suppressedEvents"], 9)
            eids = {e["event_id"] for e in res["events"]}
            # 3 events + 1 segment metadata event = 4 unique event_ids (zero collision drops!)
            self.assertEqual(len(eids), 4)

    def test_human_rules_never_misclassify_spoken_summary_as_verbatim_typed_prompt(self) -> None:
        spoken = humanRules.decide(
            {
                "product": "skydive",
                "role": "user",
                "kind": "message",
                "text": "Review the user's recordings.",
                "source_flags": json.dumps({"skydive_record": "task", "source": "spoken_summary", "hidden": True}),
                "is_subagent": False,
                "seq": 0,
            }
        )
        self.assertEqual(spoken["author"], "notDarrell")
        self.assertEqual(spoken["rule"], "skydive.spokenSummary")

        typed = humanRules.decide(
            {
                "product": "skydive",
                "role": "user",
                "kind": "message",
                "text": "Check latency now",
                "source_flags": json.dumps({"skydive_record": "task", "source": "typed", "hidden": False}),
                "is_subagent": False,
                "seq": 0,
            }
        )
        self.assertEqual(typed["author"], "darrell")
        self.assertEqual(typed["rule"], "skydive.typedTask")


if __name__ == "__main__":
    unittest.main(verbosity=2)
