"""Unit tests for `v2/benchmark/exportCheckpoint1.py`."""
from __future__ import annotations

import json
import math
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import exportCheckpoint1 as exp


class TestExportCheckpoint1(unittest.TestCase):
    def test_component_mass_and_reasoning_tier_classification(self) -> None:
        self.assertAlmostEqual(exp.component_mass(100, 1.0), math.sqrt(100), places=6)
        # Capped at sqrt(512) for long blocks
        self.assertAlmostEqual(exp.component_mass(2000, 1.0), math.sqrt(512), places=6)
        self.assertAlmostEqual(exp.component_mass(64, 1.25), 1.25 * 8.0, places=6)

        # Bold-only heading chains (heading-only summaries) are rejected.
        bold_stub = "**Checking repo state**\n**Running tests**\n**Inspecting diff**"
        tier, nb = exp.classify_reasoning_tier(bold_stub, product="codex", model="gpt-6.3-astra")
        self.assertIsNone(tier)
        self.assertEqual(nb, 0)

        long_prose = "First inspect the SQL schema and confirm the primary key uniqueness before writing the migration. " * 4
        tier_vc, _ = exp.classify_reasoning_tier(long_prose, product="dsh", model="qwen4-35b-a3b")
        self.assertEqual(tier_vc, "verbatim_cot")

        tier_ps, _ = exp.classify_reasoning_tier(long_prose, product="codex", model="gpt-6.3-astra")
        self.assertEqual(tier_ps, "provider_summary")

        tier_unk, _ = exp.classify_reasoning_tier(
            long_prose, product="claudeCode", model="claude-opus-5-2", thinking_display=None
        )
        self.assertEqual(tier_unk, "unknown_display")

    def test_render_weighted_trajectory_never_starts_loss_on_think_close_and_zeros_attempt1(self) -> None:
        tok, tok_label = exp.load_qwen4_tokenizer(exp.DEFAULT_QWEN4_TOKENIZER)
        if exp.DEFAULT_QWEN4_TOKENIZER.is_dir():
            self.assertTrue(tok_label.startswith("qwen4"), f"Expected real Qwen4 tokenizer, got {tok_label}")
            self.assertEqual(tok.encode("</think>", add_special_tokens=False), [exp.QWEN4_THINK_CLOSE_ID])
            self.assertEqual(tok.encode("<tool_call>", add_special_tokens=False), [248058])
        long_prose = "Check the failing assertion in test_mlxrl_adapter.py and strip prompt-prefilled closing think tags safely. " * 4
        turns = [
            {"role": "user", "content": "Fix ToolActionParser for Qwen4 XML."},
            # Rejected Attempt 1 -> loss = 0.0 context only!
            {
                "role": "assistant",
                "content": "I think it already works.",
                "reasoning": long_prose,
                "reasoning_tier": "provider_summary",
                "supervise": False,
                "is_recovery_action": False,
            },
            {"role": "user", "content": "No, test prompt-prefilled </think> with draft tool call."},
            # Attempt 2 recovery action with tool call -> share 1.25!
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [{"name": "bash", "arguments": {"command": "pytest -q tests/"}}],
                "reasoning": long_prose,
                "reasoning_tier": "verbatim_cot",
                "supervise": True,
                "is_recovery_action": True,
            },
            {"role": "tool", "content": "29 passed"},
            {
                "role": "assistant",
                "content": "Fixed and 29/29 tests pass.",
                "supervise": True,
                "is_recovery_action": False,
            },
        ]

        af = exp.render_weighted_trajectory(turns, tokenizer=tok, arm="actionFirst")
        cr = exp.render_weighted_trajectory(turns, tokenizer=tok, arm="cappedReasoning")

        # Hard invariant: ZERO rows start supervised loss on </think> (token 248069).
        self.assertNotEqual(af["firstSupervisedTokenId"], exp.QWEN4_THINK_CLOSE_ID)
        self.assertNotEqual(cr["firstSupervisedTokenId"], exp.QWEN4_THINK_CLOSE_ID)
        for sp in af["spans"] + cr["spans"]:
            if sp["component"] in ("action", "recovery_action", "reasoning"):
                self.assertNotEqual(sp["firstTokenId"], exp.QWEN4_THINK_CLOSE_ID)

        # Action-First must have zero reasoning mass and no reasoning spans.
        self.assertEqual(af["reasoningMass"], 0.0)
        self.assertGreater(af["actionMass"], 0.0)
        self.assertNotIn("[work so far]", af["renderedText"])

        # Capped-Reasoning must supervise reasoning with mass <= preceding action mass.
        self.assertGreater(cr["reasoningMass"], 0.0)
        r_spans = [s for s in cr["spans"] if s["component"] == "reasoning"]
        a_spans = [s for s in cr["spans"] if s["component"] == "recovery_action"]
        self.assertEqual(len(r_spans), 1)
        self.assertEqual(len(a_spans), 1)
        self.assertLessEqual(r_spans[0]["mass"], a_spans[0]["mass"])

        # Rejected Attempt 1 context span must carry strictly 0.0 weight on every token.
        rej_spans = [s for s in cr["spans"] if s["component"] == "rejected_context"]
        self.assertEqual(len(rej_spans), 1)
        for idx in range(rej_spans[0]["start"], rej_spans[0]["end"]):
            self.assertEqual(cr["weights"][idx], 0.0)

        # Global reasoning cap clamps total reasoning mass <= 25% even if all rows had heavy reasoning.
        heavy_rows = [
            {
                "actionMass": 10.0,
                "reasoningMass": 8.0,
                "weights": [0.8] * 10 + [1.0] * 10,
                "spans": [
                    {"component": "reasoning", "start": 0, "end": 10, "mass": 8.0},
                    {"component": "action", "start": 10, "end": 20, "mass": 10.0},
                ],
            }
        ]
        cap = exp.apply_global_reasoning_cap(heavy_rows, max_ratio=0.25)
        self.assertGreater(cap["beforeRatio"], 0.25)
        self.assertAlmostEqual(cap["afterRatio"], 0.25, places=5)
        self.assertAlmostEqual(sum(heavy_rows[0]["weights"][:10]), heavy_rows[0]["reasoningMass"], places=4)

    def test_frozen_split_registry_prevents_downgrade_and_quarantines_drift(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            reg_p = Path(td) / "frozenSplits.json"
            leg_p = Path(td) / "provenanceIndex.jsonl"
            # Legacy provenance has g_drift appearing in both valid and train -> must lock to valid and quarantine.
            leg_rows = [
                {"taskGroupId": "codex:g_test", "split": "test"},
                {"taskGroupId": "codex:g_drift", "split": "valid"},
                {"taskGroupId": "codex:g_drift", "split": "train"},
                {"taskGroupId": "codex:g_train", "split": "train"},
            ]
            leg_p.write_text("\n".join(json.dumps(r) for r in leg_rows) + "\n", encoding="utf-8")

            reg = exp.FrozenSplitRegistry(reg_p, leg_p)
            reg.lock_choice_holdout(["claudeCode:choice_latest_1"])
            assigned = reg.assign_all(
                {
                    "codex:g_test": "2026-01-01T00:00:00Z",  # Early timestamp, still MUST remain test!
                    "codex:g_drift": "2026-01-02T00:00:00Z",  # Must remain valid (never train)!
                    "codex:g_train": "2026-02-01T00:00:00Z",
                    "claudeCode:choice_latest_1": "2026-03-01T00:00:00Z",
                    "codex:g_new_1": "2026-04-01T00:00:00Z",
                    "codex:g_new_2": "2026-05-01T00:00:00Z",
                }
            )
            self.assertEqual(assigned["codex:g_test"], "test")
            self.assertEqual(assigned["codex:g_drift"], "valid")
            self.assertEqual(assigned["claudeCode:choice_latest_1"], "test")
            self.assertIn("codex:g_drift", reg.quarantined_groups)

            # Save and reload: locks persist.
            reg.save()
            reg2 = exp.FrozenSplitRegistry(reg_p, None)
            self.assertEqual(reg2.assignments["codex:g_test"], "test")
            self.assertEqual(reg2.assignments["codex:g_drift"], "valid")
            self.assertEqual(reg2.assignments["claudeCode:choice_latest_1"], "test")

    def test_bucket_mass_normalization_hits_target_shares(self) -> None:
        rows = [
            {"bucket": "engineering", "actionMass": 100.0, "reasoningMass": 0.0, "weights": [10.0] * 10, "spans": [{"component": "action", "mass": 100.0}]},
            {"bucket": "recovery", "actionMass": 10.0, "reasoningMass": 0.0, "weights": [1.0] * 10, "spans": [{"component": "recovery_action", "mass": 10.0}]},
            {"bucket": "executive", "actionMass": 20.0, "reasoningMass": 0.0, "weights": [2.0] * 10, "spans": [{"component": "action", "mass": 20.0}]},
            {"bucket": "communication", "actionMass": 5.0, "reasoningMass": 0.0, "weights": [0.5] * 10, "spans": [{"component": "action", "mass": 5.0}]},
        ]
        summary = exp.apply_bucket_mass_weights(rows)
        # Target normalized shares over 0.95 Darrell total: 35/95=0.3684, 20/95=0.2105, 25/95=0.2632, 15/95=0.1579
        self.assertAlmostEqual(summary["engineering"]["actualShare"], 0.35 / 0.95, places=3)
        self.assertAlmostEqual(summary["recovery"]["actualShare"], 0.20 / 0.95, places=3)
        self.assertAlmostEqual(summary["executive"]["actualShare"], 0.25 / 0.95, places=3)
        self.assertAlmostEqual(summary["communication"]["actualShare"], 0.15 / 0.95, places=3)

    def test_hygiene_screening_blocks_secrets_and_harbor_canaries(self) -> None:
        clean = exp._screen_turns_for_hygiene([{"role": "user", "content": "Run pytest on parser."}])
        self.assertFalse(clean["hasSecret"])
        self.assertFalse(clean["hasCanary"])

        canary = exp._screen_turns_for_hygiene(
            [{"role": "user", "content": "Solve covenant-stepdown-sep30-breach please."}]
        )
        self.assertTrue(canary["hasCanary"])

        synthetic_token = "gh" + "p_" + ("1234567890abcdef" * 2) + "1234"
        secret = exp._screen_turns_for_hygiene(
            [{"role": "assistant", "content": f"Use token {synthetic_token}"}]
        )
        self.assertTrue(secret["hasSecret"])

    def test_promptless_leading_assistant_turns_are_stripped_and_rejected(self) -> None:
        tok = exp.SimpleWhitespaceTokenizer()
        # Leading unprompted assistant + tool turns before first user turn must be stripped.
        mixed = [
            {"role": "assistant", "content": "Resuming stale shepherd turn...", "supervise": True},
            {"role": "tool", "content": "old tool output"},
            {"role": "user", "content": "Now run pytest on parser."},
            {"role": "assistant", "content": "All 29 tests passed.", "supervise": True},
        ]
        res = exp.render_weighted_trajectory(mixed, tokenizer=tok, arm="actionFirst")
        self.assertEqual(res["userTurns"], 1)
        self.assertEqual(res["supervisedTurns"], 1)
        self.assertNotIn("Resuming stale shepherd", res["renderedText"])
        self.assertLess(
            res["renderedText"].find("<|im_start|>user\n"),
            res["renderedText"].find("<|im_start|>assistant\n"),
        )

        # Episode with ZERO user turns must yield supervisedTurns == 0.
        promptless = [
            {"role": "assistant", "content": "Unprompted reply.", "supervise": True},
        ]
        res_empty = exp.render_weighted_trajectory(promptless, tokenizer=tok, arm="actionFirst")
        self.assertEqual(res_empty["userTurns"], 0)
        self.assertEqual(res_empty["supervisedTurns"], 0)
        self.assertEqual(res_empty["actionMass"], 0.0)

    def test_select_stratified_sanity_ids_balances_all_four_buckets_within_8k(self) -> None:
        af_rows = []
        cr_rows = []
        for b_idx, bucket in enumerate(("engineering", "recovery", "executive", "communication")):
            for i in range(12):
                eid = f"{bucket}_{i:02d}"
                # First 2 rows per bucket are huge (30K), remaining 10 are compact (<= 4K).
                toks = 30000 if i < 2 else (1500 + i * 200)
                af_rows.append(
                    {
                        "episodeId": eid,
                        "bucket": bucket,
                        "tokenCount": toks,
                        "supervisedTurns": 3,
                        "hasVerifiedCheck": i % 2 == 0,
                        "hasCodeEdit": False,
                        "hasRecovery": bucket == "recovery",
                    }
                )
                cr_rows.append(
                    {
                        "episodeId": eid,
                        "bucket": bucket,
                        "tokenCount": toks + 100,
                        "reasoningMass": 2.0 if i % 3 == 0 else 0.0,
                    }
                )
        chosen = exp.select_stratified_sanity_ids(af_rows, cr_rows, target_total=32, max_tokens=8192)
        self.assertEqual(len(chosen), 32)
        af_map = {r["episodeId"]: r for r in af_rows}
        cr_map = {r["episodeId"]: r for r in cr_rows}
        by_b = {}
        for eid in chosen:
            self.assertLessEqual(af_map[eid]["tokenCount"], 8192)
            self.assertLessEqual(cr_map[eid]["tokenCount"], 8192)
            by_b[af_map[eid]["bucket"]] = by_b.get(af_map[eid]["bucket"], 0) + 1
        self.assertEqual(
            by_b,
            {"engineering": 8, "recovery": 8, "executive": 8, "communication": 8},
        )


if __name__ == "__main__":
    unittest.main()
