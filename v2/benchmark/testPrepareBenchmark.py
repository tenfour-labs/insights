"""Unit tests for open-weight benchmark export, leakage isolation, Decision 3A, and screening."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

import duckdb

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import evalBenchmark  # noqa: E402
import prepareBenchmark  # noqa: E402


class TestPrepareAndEvalBenchmark(unittest.TestCase):
    def test_decision_3a_excludes_anthropic_products_and_models(self) -> None:
        self.assertTrue(prepareBenchmark.is_anthropic_completion("claudeCode", "gpt-6.2"))
        self.assertTrue(prepareBenchmark.is_anthropic_completion("codex", "claude-opus-5-5"))
        self.assertTrue(prepareBenchmark.is_anthropic_completion("opencode", "fable-5-2"))
        self.assertFalse(prepareBenchmark.is_anthropic_completion("codex", "gpt-6.2-astra"))
        self.assertFalse(prepareBenchmark.is_anthropic_completion("chatgpt", "o3"))

    def test_full_example_screening_drops_secrets_and_splits_local_vs_cloud_safe(self) -> None:
        secret_msgs = [
            {"role": "user", "content": "Help me debug"},
            {"role": "assistant", "content": "Use token sk-proj-abcdefghijklmnopqrstuvwxyz0123456789ABCDEFGH"},
        ]
        self.assertEqual(prepareBenchmark.screen_full_example(secret_msgs)["dataClass"], "droppedSecret")

        local_msgs = [
            {"role": "user", "content": "Inspect /Users/example/projects/active/tenFour/README.md"},
            {"role": "assistant", "content": "Checked the file and fixed the build."},
        ]
        self.assertEqual(prepareBenchmark.screen_full_example(local_msgs)["dataClass"], "localOnly")

        clean_msgs = [
            {"role": "user", "content": "Explain why a B-tree index speeds up range queries in SQLite."},
            {"role": "assistant", "content": "A B-tree stores keys in sorted order so range scans read contiguous leaf pages."},
        ]
        self.assertEqual(prepareBenchmark.screen_full_example(clean_msgs)["dataClass"], "cloudSafe")

    def test_end_to_end_export_zero_task_group_leakage_and_retrieval_eval(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            db_path = tmp_path / "test.duckdb"
            out_dir = tmp_path / "out"
            con = duckdb.connect(str(db_path))
            con.execute(
                """
                create table sessions (
                    product varchar, session_id varchar, parent_session_id varchar
                );
                create table human_messages (
                    human_id varchar, product varchar, client varchar, host varchar,
                    session_id varchar, session_title varchar, seq int,
                    ts_utc timestamptz, turn_index int, on_main_path boolean,
                    author varchar, signal varchar, is_canonical boolean,
                    text_typed varchar, reply_final_text varchar, model_after varchar,
                    cwd varchar, has_secret boolean, context_has_secret boolean,
                    pii_kinds varchar[]
                );
                """
            )
            # 5 task groups chronologically; group 5 includes a child subagent session
            sessions = [
                ("codex", "s1", None),
                ("codex", "s2", None),
                ("codex", "s3", None),
                ("codex", "s4", None),
                ("codex", "s5_parent", None),
                ("codex", "s5_child", "s5_parent"),
                ("claudeCode", "c1", None),
            ]
            con.executemany("insert into sessions values (?, ?, ?)", sessions)

            msgs = [
                (
                    "h1", "codex", "cli", "mac", "s1", "t1", 1, "2026-10-01T10:00:00Z", 1, True,
                    "darrell", "prompt", True,
                    "Explain how DuckDB columnar compression improves analytical scans over parquet files.",
                    "DuckDB stores each column contiguously, enabling dictionary and RLE encoding plus vectorized scans over only referenced columns.",
                    "gpt-6.2-astra", "/tmp", False, False, None,
                ),
                (
                    "h2", "codex", "cli", "mac", "s2", "t2", 1, "2026-10-10T10:00:00Z", 1, True,
                    "darrell", "prompt", True,
                    "Write a concise summary of SQLite WAL mode behavior during concurrent readers and one writer.",
                    "SQLite WAL mode appends writes to a separate write-ahead log so readers continue reading a consistent snapshot without blocking the writer.",
                    "gpt-6.2-astra", "/tmp", False, False, None,
                ),
                (
                    "h3", "codex", "cli", "mac", "s3", "t3", 1, "2026-10-20T10:00:00Z", 1, True,
                    "darrell", "prompt", True,
                    "Summarize how restic deduplicates backup chunks across multiple dated snapshots cleanly.",
                    "Restic splits files with content-defined Rabin chunking and stores each unique encrypted chunk once across all snapshots.",
                    "gpt-6.2-astra", "/tmp", False, False, None,
                ),
                (
                    "h4", "codex", "cli", "mac", "s4", "t4", 1, "2026-11-05T10:00:00Z", 1, True,
                    "darrell", "prompt", True,
                    "Inspect /Users/example/projects/active/tenFour/config and summarize the local routing rule.",
                    "The local routing rule forwards requests directly to the loopback worker without crossing external networks.",
                    "gpt-6.2-astra", "/Users/example/projects/active/tenFour", False, False, None,
                ),
                (
                    "h5a", "codex", "cli", "mac", "s5_parent", "t5", 1, "2026-12-01T10:00:00Z", 1, True,
                    "darrell", "prompt", True,
                    "Describe why pumping CFRunLoop fixes stale NSWorkspace frontmostApplication reads on macOS.",
                    "AppKit caches frontmostApplication until a one-shot CFRunLoop observer runs on the main loop, so pumping CFRunLoop refreshes it.",
                    "gpt-6.2-astra", "/tmp", False, False, None,
                ),
                (
                    "h5b", "codex", "cli", "mac", "s5_child", "t5c", 1, "2026-12-01T10:05:00Z", 1, True,
                    "darrell", "prompt", True,
                    "Verify the same CFRunLoop fix handles SIGTERM promptly without spinning the CPU at idle.",
                    "Bounding each CFRunLoop slice to 250ms and falling back to short sleeps on Finished keeps CPU near zero and exits promptly.",
                    "gpt-6.2-astra", "/tmp", False, False, None,
                ),
                # Anthropic completion must be excluded by Decision 3A
                (
                    "hc1", "claudeCode", "cli", "mac", "c1", "c1", 1, "2026-12-02T10:00:00Z", 1, True,
                    "darrell", "prompt", True,
                    "Draft a quick release note explaining the parser fix for inter-agent prompts and reasoning traces.",
                    "This release updates the parsers so inter-agent prompts and reasoning traces render accurately across providers.",
                    "claude-opus-5-5", "/tmp", False, False, None,
                ),
                # Secret in reply must be dropped by full-example screening and excluded from later prior_turns
                (
                    "hsec", "codex", "cli", "mac", "s2", "t2", 2, "2026-10-10T10:05:00Z", 2, True,
                    "darrell", "prompt", True,
                    "Check whether the backup key helper strips accidental tokens from printed logs cleanly.",
                    "Found leaked key ghp_0123456789abcdefghijklmnopqrstuvwxyzABCD inside the debug log output.",
                    "gpt-6.2-astra", "/tmp", False, False, None,
                ),
                # Next turn in s2 after hsec must survive cleanly without hsec in its prior_turns
                (
                    "h2_after_sec", "codex", "cli", "mac", "s2", "t2", 3, "2026-10-10T10:10:00Z", 3, True,
                    "darrell", "prompt", True,
                    "Confirm that the WAL checkpoint runs cleanly after closing the database handle.",
                    "Closing the last SQLite connection automatically checkpoints the WAL file back into the main database.",
                    "gpt-6.2-astra", "/tmp", False, False, None,
                ),
            ]
            con.executemany(
                "insert into human_messages values (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                msgs,
            )
            con.close()

            # Default INV-04 profile (privateAllLabs): Anthropic row (hc1) stays eligible in local & privateZdr,
            # while cloudSafe keeps commercial-clean non-Anthropic rows.
            manifest = prepareBenchmark.export_benchmark(db_path=db_path, out_dir=out_dir)
            self.assertEqual(manifest["profile"], "privateAllLabs")
            self.assertEqual(manifest["leakageCheck"]["groupOverlap"], 0)
            self.assertEqual(manifest["counts"]["dropped"].get("excludedAnthropic3A", 0), 0)
            self.assertEqual(manifest["counts"]["dropped"]["fullExampleSecretScreen"], 1)
            # Parent s5_parent and child s5_child must stay grouped together in the same split
            prov_rows = evalBenchmark.load_jsonl(out_dir / "provenanceIndex.jsonl")
            by_id = {r["id"]: r for r in prov_rows}
            self.assertEqual(by_id["h5a"]["split"], by_id["h5b"]["split"])
            self.assertIn("hc1", by_id)
            self.assertTrue(by_id["hc1"]["isAnthropic"])
            self.assertIsNotNone(by_id["hc1"]["localOrdinal"])
            self.assertIsNotNone(by_id["hc1"]["privateZdrOrdinal"])
            self.assertIsNone(by_id["hc1"]["cloudSafeOrdinal"])

            # Local and privateZdr include all 8 non-secret rows (including h4 localOnly and hc1 Anthropic);
            # cloudSafe keeps the 6 non-Anthropic cloudSafe rows.
            cloud_total = sum(manifest["counts"]["exportedCloudSafe"].values())
            local_total = sum(manifest["counts"]["exportedLocal"].values())
            zdr_total = sum(manifest["counts"]["exportedPrivateZdr"].values())
            self.assertEqual(local_total, 8)
            self.assertEqual(zdr_total, 8)
            self.assertEqual(cloud_total, 6)
            train_text = (out_dir / "local" / "train.jsonl").read_text(encoding="utf-8")
            self.assertNotIn("ghp_0123456789", train_text)

            # Opt-in commercialClean profile enforces Decision 3A exclusion explicitly
            cc_dir = tmp_path / "out_cc"
            cc_manifest = prepareBenchmark.export_benchmark(
                db_path=db_path, out_dir=cc_dir, profile="commercialClean"
            )
            self.assertEqual(cc_manifest["profile"], "commercialClean")
            self.assertEqual(cc_manifest["counts"]["dropped"]["excludedAnthropic3A"], 1)
            self.assertEqual(sum(cc_manifest["counts"]["exportedLocal"].values()), 7)
            cc_holdout = evalBenchmark.load_jsonl(cc_dir / "eval" / "holdoutFull.jsonl")
            self.assertEqual({r["id"] for r in cc_holdout}, {"h5a", "h5b"})

            # Verify provenanceIndex.jsonl tracks exact cloudSafe ordinals, row SHA-256 digests, and prior-turn lineage
            self.assertIn("h2_after_sec", by_id)
            p_after = by_id["h2_after_sec"]
            self.assertEqual(p_after["dataClass"], "cloudSafe")
            self.assertIsInstance(p_after["cloudSafeOrdinal"], int)
            self.assertEqual(p_after["contributingEventIds"], ["h2", "h2_after_sec"])
            self.assertIn("codex:s2:1", p_after["contributingTurnKeys"])
            self.assertIn("codex:s2:3", p_after["contributingTurnKeys"])
            self.assertEqual(p_after["contributingSessionIds"], ["s2"])
            self.assertTrue(p_after["buildVersion"])
            # CloudSafe JSONL still holds only {"messages": ...} and matches rowSha256 byte-for-byte
            cs_lines = (out_dir / "cloudSafe" / f"{p_after['split']}.jsonl").read_text(encoding="utf-8").splitlines()
            raw_line = cs_lines[p_after["cloudSafeOrdinal"]]
            self.assertEqual(sorted(json.loads(raw_line).keys()), ["messages"])
            import hashlib
            self.assertEqual(p_after["rowSha256"], hashlib.sha256(raw_line.encode("utf-8")).hexdigest())
            # localOnly row (h4) must have cloudSafeOrdinal = None
            self.assertIsNone(by_id["h4"]["cloudSafeOrdinal"])
            self.assertIsInstance(by_id["h4"]["localOrdinal"], int)
            self.assertTrue(manifest.get("buildVersion"))
            self.assertTrue(manifest.get("provenanceIndexSha256"))

            # Reasoning <think> block stripping scores only visible answer
            sc = evalBenchmark.score_response("<think>Check em dash — draft.</think>\n\nDirect answer without banned words.")
            self.assertTrue(sc["noEmDash"])
            self.assertTrue(sc["houseStyleAllPass"])

            # Verify both MLX LoRA configs enable prompt loss masking and Qwen4 excludes router/ngram keys
            cfg_text = (out_dir / "mlxLoraQwen38_27B.yaml").read_text(encoding="utf-8")
            self.assertIn("mask_prompt: true", cfg_text)
            q4_cfg = (out_dir / "mlxLoraQwen4_35B_Abliterated.yaml").read_text(encoding="utf-8")
            self.assertIn("mask_prompt: true", q4_cfg)
            self.assertIn("self_attn.q_proj", q4_cfg)
            self.assertNotIn("mlp.gate", q4_cfg)
            self.assertNotIn("ngram_embedding", q4_cfg)

            # Run reference-backend eval with train-only BM25 retrieval on commercialClean holdout (h5a, h5b)
            ev = evalBenchmark.run_eval(
                export_dir=cc_dir,
                backend="reference",
                model=None,
                adapter_path=None,
                base_url=None,
                api_key_env="FIREWORKS_API_KEY",
                retrieval="bm25",
                retrieval_k=2,
                cloud_safe_only=True,
                limit=10,
                max_tokens=256,
                temperature=0.0,
            )
            self.assertEqual(ev["evaluatedCount"], 2)
            self.assertEqual(ev["passRates"]["houseStyleAllPass"], 1.0)

            # And on default privateAllLabs holdout (includes hc1 chronologically last)
            ev_priv = evalBenchmark.run_eval(
                export_dir=out_dir,
                backend="reference",
                model=None,
                adapter_path=None,
                base_url=None,
                api_key_env="FIREWORKS_API_KEY",
                retrieval="bm25",
                retrieval_k=2,
                cloud_safe_only=False,
                limit=10,
                max_tokens=256,
                temperature=0.0,
            )
            self.assertEqual(ev_priv["evaluatedCount"], 1)

            # Safety guard: refusing non-cloudSafe rows to remote OpenAI/Fireworks endpoint
            with self.assertRaises(RuntimeError):
                evalBenchmark.run_eval(
                    export_dir=out_dir,
                    backend="openai",
                    model="accounts/fireworks/models/test",
                    adapter_path=None,
                    base_url="https://api.fireworks.ai/inference/v1",
                    api_key_env="FIREWORKS_API_KEY",
                    retrieval="none",
                    retrieval_k=0,
                    cloud_safe_only=False,
                    limit=1,
                    max_tokens=64,
                    temperature=0.0,
                )


if __name__ == "__main__":
    unittest.main()
