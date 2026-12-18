"""Tests for `v2/readers/teamup.py` (discovery, deduplication, gapless seq, verbatim thinking)."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import teamup


def _make_fake_launch(runs_dir: Path, launch_name: str, *, session_id: str, thinking_text: str) -> Path:
    ldir = runs_dir / launch_name
    ldir.mkdir(parents=True, exist_ok=True)
    (ldir / "prompt.md").write_text("Review the checkpoint pipeline.", encoding="utf-8")
    events = [
        {
            "type": "system",
            "subtype": "init",
            "session_id": session_id,
            "model": "claude-fable-5-2",
        },
        {
            "type": "assistant",
            "session_id": session_id,
            "message": {
                "id": "msg_1",
                "model": "claude-fable-5-2",
                "role": "assistant",
                "content": [
                    {
                        "type": "thinking",
                        "thinking": thinking_text,
                        "signature": "sig_opaque_xyz",
                    },
                    {
                        "type": "text",
                        "text": "Verified: all checks pass.",
                    },
                ],
            },
        },
        {
            "type": "result",
            "subtype": "success",
            "session_id": session_id,
            "result": "Verified: all checks pass.",
        },
    ]
    with open(ldir / "events.jsonl", "w", encoding="utf-8") as fh:
        for ev in events:
            fh.write(json.dumps(ev) + "\n")
    (ldir / "result.json").write_text(
        json.dumps(
            {
                "agent": "claude",
                "provider": "claude",
                "model": "claude-fable-5-2",
                "session_id": session_id,
                "exit_code": 0,
            }
        ),
        encoding="utf-8",
    )
    return ldir


class TestTeamupReader(unittest.TestCase):
    def test_discovers_lake_runs_dedupes_and_preserves_verbatim_thinking(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            lake_raw = root / "lake" / "raw"
            thinking = "Step 1: inspect parser. Step 2: verify exact Qwen4 XML round-trip."

            # Two snapshots containing the exact same launch -> must deduplicate to 1 copy.
            r1 = lake_raw / "20261213_daily" / "macLive" / "teamupRuns" / "proj__runs"
            r2 = lake_raw / "20261214_daily" / "macLive" / "teamupRuns" / "proj__runs"
            _make_fake_launch(r1, "20261213-010000-111-claude-audit", session_id="sess-teamup-1", thinking_text=thinking)
            _make_fake_launch(r2, "20261213-010000-111-claude-audit", session_id="sess-teamup-1", thinking_text=thinking)

            sources = teamup.discover_all_teamup_sources(lake_raw=str(lake_raw), include_live=False)
            self.assertEqual(len(sources), 2)

            rows, stats = teamup.collect_teamup_rows(sources, root=str(root))
            self.assertGreater(stats["unique_rows"], 0)
            self.assertEqual(stats["sources_decoded"], 2)
            # Zero duplicate event_ids and gapless seq per session.
            eids = [r["event_id"] for r in rows]
            self.assertEqual(len(eids), len(set(eids)))
            by_sess: dict[str, list[int]] = {}
            for r in rows:
                self.assertEqual(r["product"], "teamup")
                self.assertTrue(r["lake_path"].startswith("raw/"))
                by_sess.setdefault(r["session_id"], []).append(r["seq"])
            for sid, seqs in by_sess.items():
                self.assertEqual(seqs, list(range(len(seqs))), f"gap in seq for {sid}")

            # Verbatim thinking preserved in rows.
            thinking_rows = [r for r in rows if r["kind"] == "thinking"]
            self.assertTrue(any(thinking in (r["text"] or "") for r in thinking_rows))


if __name__ == "__main__":
    unittest.main()
