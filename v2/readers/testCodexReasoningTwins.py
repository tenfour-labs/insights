"""Tests for Codex event_msg/item_completed Reasoning twin deduplication in codex.py."""

from __future__ import annotations

import collections
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(__file__))
import codex as codex_reader


class _FakeWriter:
    def __init__(self) -> None:
        self.rows: list[dict] = []

    def add(self, **row) -> None:
        self.rows.append(row)


class CodexReasoningTwinsTest(unittest.TestCase):
    def _run_rollout(self, records: list[dict]) -> list[dict]:
        with tempfile.TemporaryDirectory() as td:
            lake_root = Path(td) / "lake"
            raw_dir = lake_root / "raw" / "20261214_test" / "macLive" / "codexSessions" / "2026" / "12" / "14"
            raw_dir.mkdir(parents=True, exist_ok=True)
            rollout = raw_dir / "rollout-2026-12-14T00-00-00-11111111-2222-3333-4444-555555555555.jsonl"
            rollout.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")

            orig_lake_abs = codex_reader._lake_abs
            codex_reader._lake_abs = lambda rel: str(lake_root / rel)
            try:
                rel = str(rollout.relative_to(lake_root))
                scan = codex_reader.scan_copy(rel)
                info = {
                    "sid": scan["sid"],
                    "rel": rel,
                    "lake_path": rel,
                    "host": "mac",
                    "meta0": scan["meta0"],
                    "first_model": scan["first_model"],
                    "client": "cli",
                    "title": None,
                    "parent": None,
                    "is_subagent": False,
                    "state": {},
                    "spawn_edge": None,
                    "imported": None,
                    "copies": 1,
                    "replayed": None,
                    "fork_end": 0,
                    "off_ranges": scan["off_ranges"],
                    "ri_reasoning_digests": scan["ri_reasoning_digests"],
                    "bytes": scan["bytes"],
                }
                writer = _FakeWriter()
                stats = collections.Counter()
                em = codex_reader.SessionEmitter(writer, info, stats)
                for idx, rec in enumerate(records):
                    em.record(idx + 1, idx, rec)
                return writer.rows
            finally:
                codex_reader._lake_abs = orig_lake_abs

    def test_empty_and_identical_twins_become_meta_while_unique_and_raw_stay_thinking(self) -> None:
        enc_blob_1 = "gAAAAABrTestEncryptedBlobOne" + ("X" * 300)
        enc_blob_2 = "gAAAAABrTestEncryptedBlobTwo" + ("Y" * 300)
        enc_blob_3 = "gAAAAABrTestEncryptedBlobThree" + ("Z" * 300)
        records = [
            {
                "timestamp": "2026-12-14T00:00:00.000Z",
                "type": "session_meta",
                "payload": {"id": "11111111-2222-3333-4444-555555555555", "cwd": "/tmp", "originator": "codex_exec"},
            },
            {
                "timestamp": "2026-12-14T00:00:00.100Z",
                "type": "turn_context",
                "payload": {"model": "gpt-6.3-astra", "turn_id": "t1"},
            },
            # Case 1: Empty item_completed Reasoning paired with encrypted response_item reasoning
            {
                "timestamp": "2026-12-14T00:00:01.000Z",
                "type": "event_msg",
                "payload": {
                    "type": "item_completed",
                    "turn_id": "t1",
                    "item": {"type": "Reasoning", "id": "rs_empty_twin", "summary_text": [], "raw_content": []},
                },
            },
            {
                "timestamp": "2026-12-14T00:00:01.002Z",
                "type": "response_item",
                "payload": {
                    "type": "reasoning",
                    "id": "rs_empty_twin",
                    "summary": [],
                    "encrypted_content": enc_blob_1,
                },
            },
            # Case 2: Identical summary item_completed Reasoning paired with response_item reasoning
            {
                "timestamp": "2026-12-14T00:00:02.000Z",
                "type": "event_msg",
                "payload": {
                    "type": "item_completed",
                    "turn_id": "t1",
                    "item": {
                        "type": "Reasoning",
                        "id": "rs_same_summary",
                        "summary_text": ["**Checking invariant gates**"],
                        "raw_content": [],
                    },
                },
            },
            {
                "timestamp": "2026-12-14T00:00:02.002Z",
                "type": "response_item",
                "payload": {
                    "type": "reasoning",
                    "id": "rs_same_summary",
                    "summary": [{"type": "summary_text", "text": "**Checking invariant gates**"}],
                    "encrypted_content": enc_blob_2,
                },
            },
            # Case 3: Standalone item_completed Reasoning with NO response_item twin (older paginated rollout)
            {
                "timestamp": "2026-12-14T00:00:03.000Z",
                "type": "event_msg",
                "payload": {
                    "type": "item_completed",
                    "turn_id": "t1",
                    "item": {
                        "type": "Reasoning",
                        "id": "rs_orphan",
                        "summary_text": ["Unique historical reasoning text"],
                        "raw_content": [],
                    },
                },
            },
            # Case 4: item_completed Reasoning carrying extra raw_content not in response_item MUST stay thinking
            {
                "timestamp": "2026-12-14T00:00:04.000Z",
                "type": "event_msg",
                "payload": {
                    "type": "item_completed",
                    "turn_id": "t1",
                    "item": {
                        "type": "Reasoning",
                        "id": "rs_has_raw",
                        "summary_text": ["**Header**"],
                        "raw_content": ["Extra raw reasoning text preserved"],
                    },
                },
            },
            {
                "timestamp": "2026-12-14T00:00:04.002Z",
                "type": "response_item",
                "payload": {
                    "type": "reasoning",
                    "id": "rs_has_raw",
                    "summary": [{"type": "summary_text", "text": "**Header**"}],
                    "encrypted_content": enc_blob_3,
                },
            },
        ]

        rows = self._run_rollout(records)
        # Zero records dropped: 1 session_meta + 1 turn_context + 7 reasoning records = 9 rows
        self.assertEqual(len(rows), 9)

        by_key = {(r["native_id"], json.loads(r["source_flags"]).get("record")): r for r in rows if r["native_id"]}

        # Case 1: empty twin is meta with duplicate_of_response_item=True; response_item stays thinking with verbatim encrypted_content
        c1_ic = by_key[("rs_empty_twin", "event_msg")]
        c1_ri = by_key[("rs_empty_twin", "response_item")]
        self.assertEqual(c1_ic["kind"], "meta")
        self.assertEqual(c1_ic["role"], "meta")
        self.assertTrue(json.loads(c1_ic["source_flags"]).get("duplicate_of_response_item"))
        self.assertIsNotNone(c1_ic["content_json"])
        self.assertEqual(c1_ri["kind"], "thinking")
        self.assertEqual(json.loads(c1_ri["content_json"])["encrypted_content"], enc_blob_1)

        # Case 2: identical summary twin is meta; response_item stays thinking with summary + verbatim encrypted_content
        c2_ic = by_key[("rs_same_summary", "event_msg")]
        c2_ri = by_key[("rs_same_summary", "response_item")]
        self.assertEqual(c2_ic["kind"], "meta")
        self.assertTrue(json.loads(c2_ic["source_flags"]).get("duplicate_of_response_item"))
        self.assertEqual(c2_ri["kind"], "thinking")
        self.assertEqual(c2_ri["text"], "**Checking invariant gates**")
        self.assertEqual(json.loads(c2_ri["content_json"])["encrypted_content"], enc_blob_2)

        # Case 3: orphan stays thinking
        c3_ic = by_key[("rs_orphan", "event_msg")]
        self.assertEqual(c3_ic["kind"], "thinking")
        self.assertEqual(c3_ic["text"], "Unique historical reasoning text")

        # Case 4: item_completed with raw_content stays thinking
        c4_ic = by_key[("rs_has_raw", "event_msg")]
        self.assertEqual(c4_ic["kind"], "thinking")
        self.assertIn("Extra raw reasoning text preserved", c4_ic["text"])

        # Exactly 5 thinking rows (not 7): rs_empty_twin(ri), rs_same_summary(ri), rs_orphan(ic), rs_has_raw(ic+ri)
        thinking_rows = [r for r in rows if r["kind"] == "thinking"]
        self.assertEqual(len(thinking_rows), 5)


if __name__ == "__main__":
    unittest.main()
