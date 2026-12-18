"""Unit tests for untruncated Studio episode inspection, Attempt 1 vs 2 tool diff, and pagination."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

import duckdb

HERE = Path(__file__).resolve().parent
V2_ROOT = HERE.parent
if str(V2_ROOT) not in sys.path:
    sys.path.insert(0, str(V2_ROOT))
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from studio import episodeInspector, studioEngine  # noqa: E402


class TestEpisodeInspectorAndPagination(unittest.TestCase):
    def _build_fixture_db(self, db_path: Path) -> None:
        con = duckdb.connect(str(db_path))
        con.execute(
            """
            CREATE TABLE human_messages (
                human_id VARCHAR, product VARCHAR, client VARCHAR, host VARCHAR,
                session_id VARCHAR, session_title VARCHAR, seq INTEGER,
                ts_utc TIMESTAMPTZ, turn_index INTEGER, on_main_path BOOLEAN,
                author VARCHAR, signal VARCHAR, modality VARCHAR, rule VARCHAR,
                is_canonical BOOLEAN, text_raw VARCHAR, text_typed VARCHAR,
                prev_assistant_text VARCHAR, next_assistant_text VARCHAR, reply_final_text VARCHAR,
                model_before VARCHAR, model_after VARCHAR, tool_calls_after BIGINT,
                cwd VARCHAR, git_branch VARCHAR, has_secret BOOLEAN, context_has_secret BOOLEAN,
                before_seq_from INTEGER, before_seq_to INTEGER,
                after_seq_from INTEGER, after_seq_to INTEGER
            );
            CREATE TABLE events (
                event_id VARCHAR, product VARCHAR, session_id VARCHAR, seq INTEGER,
                native_id VARCHAR, parent_native_id VARCHAR, ts_utc TIMESTAMPTZ,
                role VARCHAR, kind VARCHAR, model VARCHAR, text VARCHAR,
                content_json VARCHAR, source_flags VARCHAR
            );
            """
        )

        # Build 30 correction rows to verify pagination beyond 24, plus a rich episode on turn 2 of sess-rich
        hm_rows = []
        hm_rows.append(
            (
                "h_incite", "claudeCode", "cli", "mac", "sess-rich", "Mouse wheel fix", 1,
                "2026-12-10T10:00:00Z", 1, True, "darrell", "prompt", "typed", "",
                True, "Fix my mouse wheel scrolling on macOS.", "Fix my mouse wheel scrolling on macOS.",
                "", "", "", "", "claude-fable-5-2", 1, "/Users/example/cfg", "main", False, False,
                None, None, 2, 5,
            )
        )
        hm_rows.append(
            (
                "h_intervene", "claudeCode", "cli", "mac", "sess-rich", "Mouse wheel fix", 6,
                "2026-12-10T10:05:00Z", 2, True, "darrell", "prompt", "typed", "",
                True, "No, that broke smooth scrolling, check Logitech config instead.",
                "No, that broke smooth scrolling, check Logitech config instead.",
                "I updated Karabiner and restarted the daemon so scroll direction is inverted.",
                "I reverted Karabiner and configured Logitech smooth scrolling; tests passed.",
                "I reverted Karabiner and configured Logitech smooth scrolling; tests passed.",
                "claude-fable-5-2", "claude-fable-5-2", 2, "/Users/example/cfg", "main", False, False,
                2, 5, 7, 13,
            )
        )
        hm_rows.append(
            (
                "h_confirm", "claudeCode", "cli", "mac", "sess-rich", "Mouse wheel fix", 14,
                "2026-12-10T10:08:00Z", 3, True, "darrell", "prompt", "typed", "",
                True, "it works perfectly now, thanks", "it works perfectly now, thanks",
                "", "", "", "claude-fable-5-2", "claude-fable-5-2", 0, "/Users/example/cfg", "main", False, False,
                7, 13, None, None,
            )
        )
        for i in range(28):
            hm_rows.append(
                (
                    f"h_page_{i:02d}", "codex", "cli", "mac", f"sess-{i:02d}", f"Session {i}", 10,
                    f"2026-12-01T00:{i:02d}:00Z", 2, True, "darrell", "prompt", "typed", "",
                    True, f"No, fix the broken check in module {i} right now.",
                    f"No, fix the broken check in module {i} right now.",
                    f"Attempt 1 output for module {i} with enough length to match correction filter cleanly.",
                    f"Attempt 2 fixed output for module {i} with full details after re-checking module {i}.",
                    f"Attempt 2 fixed output for module {i} with full details after re-checking module {i}.",
                    "example-model", "example-model", 2, "/tmp/repo", "main", False, False,
                    1, 9, 11, 15,
                )
            )
        con.executemany(
            "INSERT INTO human_messages VALUES (" + ",".join("?" for _ in range(31)) + ")",
            hm_rows,
        )

        long_reasoning = (
            "The user says smooth scrolling broke after modifying Karabiner. "
            "Instead of modifying global wheel inversion, I should inspect the Logitech daemon settings, "
            "revert the Karabiner rule, and run the scroll verification script to confirm smooth wheel steps."
        )
        long_output = "LOGITECH_CHECK_OK " + ("verified_line " * 80)  # > 1,000 chars: must NOT be truncated!
        events = [
            # Attempt 1 (seq 2..5)
            (
                "e2", "claudeCode", "sess-rich", 2, "n2", None, "2026-12-10T10:01:00Z",
                "assistant", "thinking", "claude-fable-5-2", "",
                json.dumps({"type": "thinking", "thinking": "", "signature": "SIG_OPAQUE_VERBATIM_1234567890"}),
                json.dumps({"thinkingDisplay": "omitted"}),
            ),
            (
                "e3", "claudeCode", "sess-rich", 3, "n3", None, "2026-12-10T10:01:10Z",
                "assistant", "tool_call", "claude-fable-5-2", "Edit\n{\"file_path\":\"/Users/example/cfg/karabiner.json\"}",
                json.dumps({"type": "tool_use", "id": "tu_1", "name": "Edit", "input": {"file_path": "/Users/example/cfg/karabiner.json", "new_string": "{\"invert\":true}"}}),
                "{}",
            ),
            (
                "e4", "claudeCode", "sess-rich", 4, "n4", "n3", "2026-12-10T10:01:15Z",
                "user", "tool_result", "claude-fable-5-2", "Edited karabiner.json",
                json.dumps({"type": "tool_result", "tool_use_id": "tu_1", "is_error": False, "content": "Edited karabiner.json"}),
                "{}",
            ),
            (
                "e5", "claudeCode", "sess-rich", 5, "n5", None, "2026-12-10T10:01:20Z",
                "assistant", "message", "claude-fable-5-2",
                "I updated Karabiner and restarted the daemon so scroll direction is inverted.",
                "{}", "{}",
            ),
            # Attempt 2 (seq 7..13)
            (
                "e7", "claudeCode", "sess-rich", 7, "n7", None, "2026-12-10T10:05:10Z",
                "assistant", "thinking", "claude-fable-5-2", "**Checking Logitech**",
                "{}", json.dumps({"thinkingDisplay": "summarized"}),
            ),
            (
                "e8", "claudeCode", "sess-rich", 8, "n8", None, "2026-12-10T10:05:15Z",
                "assistant", "thinking", "claude-fable-5-2", long_reasoning,
                json.dumps({"type": "thinking", "thinking": long_reasoning, "signature": "SIG_A2_VERBATIM"}),
                json.dumps({"thinkingDisplay": "summarized"}),
            ),
            (
                "e9", "claudeCode", "sess-rich", 9, "n9", None, "2026-12-10T10:05:20Z",
                "assistant", "tool_call", "claude-fable-5-2", "Edit\n{\"file_path\":\"/Users/example/cfg/logitech.json\"}",
                json.dumps({"type": "tool_use", "id": "tu_2", "name": "Edit", "input": {"file_path": "/Users/example/cfg/logitech.json", "new_string": "{\"smooth\":true}"}}),
                "{}",
            ),
            (
                "e10", "claudeCode", "sess-rich", 10, "n10", "n9", "2026-12-10T10:05:25Z",
                "user", "tool_result", "claude-fable-5-2", "Updated logitech.json",
                json.dumps({"type": "tool_result", "tool_use_id": "tu_2", "is_error": False, "content": "Updated logitech.json"}),
                "{}",
            ),
            (
                "e11", "claudeCode", "sess-rich", 11, "n11", None, "2026-12-10T10:05:30Z",
                "assistant", "tool_call", "claude-fable-5-2", "Bash\n{\"command\":\"pytest tests/test_scroll.py\"}",
                json.dumps({"type": "tool_use", "id": "tu_3", "name": "Bash", "input": {"command": "pytest tests/test_scroll.py"}}),
                "{}",
            ),
            (
                "e12", "claudeCode", "sess-rich", 12, "n12", "n11", "2026-12-10T10:05:35Z",
                "user", "tool_result", "claude-fable-5-2", long_output,
                json.dumps({"type": "tool_result", "tool_use_id": "tu_3", "is_error": False, "content": long_output}),
                "{}",
            ),
            (
                "e13", "claudeCode", "sess-rich", 13, "n13", None, "2026-12-10T10:05:40Z",
                "assistant", "message", "claude-fable-5-2",
                "I reverted Karabiner and configured Logitech smooth scrolling; tests passed.",
                "{}", "{}",
            ),
        ]
        con.executemany(
            "INSERT INTO events VALUES (" + ",".join("?" for _ in range(13)) + ")",
            events,
        )
        con.close()

    def test_pagination_beyond_24_and_full_untruncated_episode_diff(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "corpus.duckdb"
            self._build_fixture_db(db_path)

            store = studioEngine.StudioStore(
                db_path=root / "studio.sqlite",
                active_release_path=root / "release.json",
            )
            svc = studioEngine.StudioService(
                corpus_engine=None,
                store=store,
                benchmark_dir=root / "bench",
                models_dir=root / "models",
                hf_cache_dir=root / "hf",
                covenant_dir=root / "cov",
                manifest_dir=root / "man",
                gpu_lock_path=root / "gpu.lock",
            )
            p1 = svc.mine_training_pairs(limit_dpo=24, offset_dpo=0, corpus_db_path=db_path)
            p2 = svc.mine_training_pairs(limit_dpo=24, offset_dpo=24, corpus_db_path=db_path)
            self.assertEqual(p1["pagination"]["dpo"]["filteredTotal"], 29)
            self.assertEqual(len(p1["correctionPairs"]), 24)
            self.assertTrue(p1["pagination"]["dpo"]["hasMore"])
            self.assertEqual(p1["pagination"]["dpo"]["nextOffset"], 24)
            self.assertEqual(len(p2["correctionPairs"]), 5)
            self.assertFalse(p2["pagination"]["dpo"]["hasMore"])
            self.assertTrue({x["humanId"] for x in p1["correctionPairs"]}.isdisjoint({x["humanId"] for x in p2["correctionPairs"]}))

            # Search filter narrows cleanly
            ps = svc.mine_training_pairs(limit_dpo=24, search_query="Logitech", corpus_db_path=db_path)
            self.assertEqual(ps["pagination"]["dpo"]["filteredTotal"], 1)
            self.assertEqual(ps["correctionPairs"][0]["humanId"], "h_intervene")

            # Full episode inspection returns inciting prompt, verbatim reasoning, opaque signature, untruncated tool output, tool diff, and capped loss preview
            ep = svc.get_episode_inspection(human_id="h_intervene", corpus_db_path=db_path)
            self.assertTrue(ep["ok"])
            self.assertEqual(ep["incitingPrompt"]["text"], "Fix my mouse wheel scrolling on macOS.")
            self.assertEqual(ep["nextHumanTurn"]["text"], "it works perfectly now, thanks")
            self.assertEqual(len(ep["attempt1"]["toolCalls"]), 1)
            self.assertEqual(len(ep["attempt2"]["toolCalls"]), 2)
            # Untruncated tool output (> 1,000 chars preserved verbatim)
            self.assertGreater(len(ep["attempt2"]["toolCalls"][1]["result"]["output"]), 1000)
            # Opaque blob metadata preserved on empty Attempt 1 thinking block
            self.assertEqual(ep["attempt1"]["reasoning"][0]["fidelity"], "opaque_only")
            self.assertEqual(ep["attempt1"]["reasoning"][0]["opaqueBlobs"][0]["field"], "signature")
            # Tool diff spots new file & check pass
            self.assertIn("/Users/example/cfg/logitech.json", ep["toolDiff"]["addedFiles"])
            self.assertEqual(ep["toolDiff"]["checkTransition"], "passed_after_intervention")
            # Training preview omits bold-heading stub (seq 7), supervises verified prose (seq 8), keeps reasoning <= 25% of mass
            tp = ep["trainingPreview"]
            self.assertEqual(tp["proposedLabel"], "confirmed_recovery")
            self.assertLessEqual(tp["componentMassPct"]["reasoning"], 25.1)
            self.assertTrue(any(om["seq"] == 7 and om["fidelity"] == "bold_heading_stub" for om in tp["omittedSpans"]))
            self.assertIn("PASS", tp["prematureThinkCloseGuard"])


if __name__ == "__main__":
    unittest.main()
