"""Unit tests for `v2/studio/taskWorkbench.py`."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import taskWorkbench as tw


class TestTaskWorkbench(unittest.TestCase):
    def test_parse_rendered_turns_extracts_reasoning_tool_calls_and_modes(self) -> None:
        rendered = (
            "<|im_start|>system\nReasoning effort is set to high.<|im_end|>\n"
            "<|im_start|>system\nCompanion prompt.<|im_end|>\n"
            "<|im_start|>user\nRun pytest on the parser.<|im_end|>\n"
            "<|im_start|>assistant\n<think></think>I think it is fine.<|im_end|>\n"
            "<|im_start|>user\nNo, actually run it.<|im_end|>\n"
            "<|im_start|>assistant\n<think>Check tests first via bash.</think>"
            "<tool_call>\n<function=bash>\n<parameter=command>\npytest -q\n</parameter>\n</function>\n</tool_call><|im_end|>\n"
            "<|im_start|>tool\n29 passed\n<|im_end|>\n"
            "<|im_start|>assistant\n<think></think>All 29 tests pass.<|im_end|>\n"
        )
        spans = [
            {"turnIndex": 1, "component": "rejected_context", "mass": 0.0},
            {"turnIndex": 3, "component": "reasoning", "tier": "provider_summary", "mass": 1.2, "tokenCount": 6, "firstTokenId": 100},
            {"turnIndex": 3, "component": "recovery_action", "mass": 5.5, "tokenCount": 18, "firstTokenId": 248058},
            {"turnIndex": 5, "component": "action", "mass": 3.0, "tokenCount": 7, "firstTokenId": 999},
        ]
        turns = tw.parse_rendered_turns(rendered, spans)
        self.assertEqual(len(turns), 6)
        self.assertEqual(turns[0]["role"], "user")
        self.assertEqual(turns[1]["mode"], "context")
        self.assertEqual(turns[3]["mode"], "recovery")
        self.assertEqual(turns[3]["reasoning"], "Check tests first via bash.")
        self.assertEqual(turns[3]["toolCalls"], [{"name": "bash", "arguments": {"command": "pytest -q"}}])
        self.assertEqual(turns[5]["mode"], "learn")
        self.assertEqual(turns[5]["content"], "All 29 tests pass.")

    def test_save_edit_revert_and_mechanical_checks_cycle(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            exp_dir = Path(td) / "exports"
            (exp_dir / "sanity32").mkdir(parents=True)
            sample_row = {
                "episodeId": "ep_001",
                "taskGroupId": "codex:s1",
                "product": "codex",
                "sessionId": "s1",
                "bucket": "engineering",
                "split": "train",
                "modality": "text",
                "tokenCount": 42,
                "supervisedTurns": 1,
                "firstSupervisedIdx": 20,
                "firstSupervisedTokenId": 1234,
                "actionMass": 4.0,
                "reasoningMass": 0.0,
                "spans": [{"turnIndex": 1, "component": "action", "mass": 4.0, "tokenCount": 5, "firstTokenId": 1234}],
                "renderedText": (
                    "<|im_start|>system\nReasoning effort is set to off.<|im_end|>\n"
                    "<|im_start|>user\nCheck git status.<|im_end|>\n"
                    "<|im_start|>assistant\n<think></think>Working tree is clean.<|im_end|>\n"
                ),
                "tokenIds": [1, 2, 3, 1234],
                "weights": [0.0, 0.0, 0.0, 1.0],
            }
            (exp_dir / "sanity32" / "actionFirst.jsonl").write_text(json.dumps(sample_row) + "\n", encoding="utf-8")

            eng = tw.TaskWorkbenchEngine(
                exports_dir=exp_dir,
                db_path=Path(td) / "wb.sqlite",
                covenant_dir=Path(td) / "no_covenant",
            )
            listed = eng.list_tasks(collection="sanity32")
            self.assertEqual(listed["total"], 1)
            self.assertFalse(listed["items"][0]["hasEdits"])

            detail = eng.get_task_detail(collection="sanity32", task_id="ep_001")
            self.assertEqual(detail["status"], 200)
            self.assertEqual(len(detail["turns"]), 2)
            self.assertTrue(detail["allPassed"])

            # Edit turn 1 mode to recovery and save overlay
            edited_turns = list(detail["turns"])
            edited_turns[1] = {**edited_turns[1], "mode": "recovery", "content": "Checked git status: 12 staged files preserved."}
            saved = eng.save_task(
                {
                    "taskKey": detail["taskKey"],
                    "collection": "sanity32",
                    "taskId": "ep_001",
                    "split": "train",
                    "title": "Check git status cleanly",
                    "bucket": "recovery",
                    "turns": edited_turns,
                }
            )
            self.assertTrue(saved["ok"])
            self.assertTrue(saved["allPassed"])
            self.assertEqual(saved["revisionNum"], 1)

            detail2 = eng.get_task_detail(collection="sanity32", task_id="ep_001")
            self.assertTrue(detail2["hasEdits"])
            self.assertEqual(detail2["bucket"], "recovery")
            self.assertEqual(len(detail2["revisions"]), 1)

            # Revert back to immutable source
            rev = eng.revert_task(task_key=detail["taskKey"])
            self.assertTrue(rev["reverted"])
            detail3 = eng.get_task_detail(collection="sanity32", task_id="ep_001")
            self.assertFalse(detail3["hasEdits"])
            self.assertEqual(detail3["bucket"], "engineering")

            # Create a brand-new custom task with a synthetic secret -> check catches it!
            synthetic_tok = "gh" + "p_" + ("1234567890abcdef" * 2) + "1234"
            created = eng.save_task(
                {
                    "collection": "custom",
                    "title": "Secret test task",
                    "bucket": "engineering",
                    "turns": [
                        {"role": "user", "content": "Check auth"},
                        {"role": "assistant", "content": f"Token is {synthetic_tok}", "mode": "learn"},
                    ],
                }
            )
            self.assertFalse(created["allPassed"])
            sec_chk = next(c for c in created["checks"] if c["id"] == "zero_secrets")
            self.assertFalse(sec_chk["passed"])


if __name__ == "__main__":
    unittest.main()
