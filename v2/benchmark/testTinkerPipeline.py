"""Unit tests for `tinkerMlxParity.py` (exact Qwen4 LoRA conversion math) and `tinkerCheckpoint1Train.py`."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import tinkerCheckpoint1Train as ttrain
import tinkerMlxParity as tpar


class TestTinkerCheckpoint1Train(unittest.TestCase):
    def test_load_weighted_rows_rejects_think_close_first_target(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            bad_p = Path(td) / "bad.jsonl"
            # Shifted target at first positive weight is 248069 (</think>) -> must raise AssertionError.
            bad_row = {
                "episodeId": "ep_bad",
                "tokenIds": [10, 20, 248068, 248069, 42],
                "weights": [0.0, 0.0, 0.0, 1.0, 1.0],
                "firstSupervisedTokenId": 42,
            }
            bad_p.write_text(json.dumps(bad_row) + "\n", encoding="utf-8")
            with self.assertRaises(AssertionError):
                ttrain.load_weighted_rows(bad_p)

            good_p = Path(td) / "good.jsonl"
            good_row = {
                "episodeId": "ep_good",
                "tokenIds": [10, 20, 248068, 248069, 42, 43],
                "weights": [0.0, 0.0, 0.0, 0.0, 0.5, 1.5],
                "firstSupervisedTokenId": 42,
            }
            good_p.write_text(json.dumps(good_row) + "\n", encoding="utf-8")
            rows = ttrain.load_weighted_rows(good_p)
            self.assertEqual(len(rows), 1)
            scale = ttrain.normalize_dataset_weights(rows)
            # Mean positive weight is (0.5 + 1.5) / 2 = 1.0 -> scale == 1.0
            self.assertAlmostEqual(scale, 1.0, places=6)

    def test_normalize_dataset_weights_preserves_exact_relative_ratios(self) -> None:
        rows = [
            {"tokenIds": [1, 2, 3, 4], "weights": [0.0, 0.0, 2.0, 4.0]},
            {"tokenIds": [1, 2, 3, 4], "weights": [0.0, 0.0, 6.0, 8.0]},
        ]
        scale = ttrain.normalize_dataset_weights(rows)
        # Positive weights are [2, 4, 6, 8], mean = 5.0 -> scale = 0.2
        self.assertAlmostEqual(scale, 0.2, places=6)
        self.assertAlmostEqual((2.0 * scale) / (6.0 * scale), 2.0 / 6.0, places=6)

    def test_parity_prompt_renderer_ends_after_empty_think(self) -> None:
        p = tpar.render_qwen4_prompt("Recall the calibration codeword for beacon 01.")
        self.assertTrue(p.endswith("<|im_start|>assistant\n<think></think>"))
        self.assertEqual(len(tpar.PARITY_PAIRS), 20)
        self.assertEqual(len({ans for _, ans in tpar.PARITY_PAIRS}), 20)


class TestTinkerToMlxConverterMath(unittest.TestCase):
    def test_exact_qkv_fusion_and_switch_expert_broadcast(self) -> None:
        try:
            import numpy as np
            from safetensors.numpy import load_file, save_file
        except ImportError:
            self.skipTest("numpy/safetensors not installed in this venv")

        rng = np.random.default_rng(7)
        r = 4
        d_in = 12
        d_q, d_k, d_v = 8, 8, 16
        d_moe = 6
        num_exp = 5

        aq = rng.normal(size=(r, d_in)).astype(np.float32)
        bq = rng.normal(size=(d_q, r)).astype(np.float32)
        ak = rng.normal(size=(r, d_in)).astype(np.float32)
        bk = rng.normal(size=(d_k, r)).astype(np.float32)
        av = rng.normal(size=(r, d_in)).astype(np.float32)
        bv = rng.normal(size=(d_v, r)).astype(np.float32)

        w1_a = rng.normal(size=(1, r, d_in)).astype(np.float32)
        w1_b = rng.normal(size=(num_exp, d_moe, r)).astype(np.float32)
        w2_a = rng.normal(size=(num_exp, r, d_moe)).astype(np.float32)
        w2_b = rng.normal(size=(1, d_in, r)).astype(np.float32)
        w3_a = rng.normal(size=(1, r, d_in)).astype(np.float32)
        w3_b = rng.normal(size=(num_exp, d_moe, r)).astype(np.float32)

        q_a = rng.normal(size=(r, d_in)).astype(np.float32)
        q_b = rng.normal(size=(d_q, r)).astype(np.float32)

        tinker_tensors = {
            "base_model.model.model.layers.0.linear_attn.in_proj_q.lora_A.weight": aq,
            "base_model.model.model.layers.0.linear_attn.in_proj_q.lora_B.weight": bq,
            "base_model.model.model.layers.0.linear_attn.in_proj_k.lora_A.weight": ak,
            "base_model.model.model.layers.0.linear_attn.in_proj_k.lora_B.weight": bk,
            "base_model.model.model.layers.0.linear_attn.in_proj_v.lora_A.weight": av,
            "base_model.model.model.layers.0.linear_attn.in_proj_v.lora_B.weight": bv,
            "base_model.model.model.layers.0.mlp.experts.w1.lora_A.weight": w1_a,
            "base_model.model.model.layers.0.mlp.experts.w1.lora_B.weight": w1_b,
            "base_model.model.model.layers.0.mlp.experts.w2.lora_A.weight": w2_a,
            "base_model.model.model.layers.0.mlp.experts.w2.lora_B.weight": w2_b,
            "base_model.model.model.layers.0.mlp.experts.w3.lora_A.weight": w3_a,
            "base_model.model.model.layers.0.mlp.experts.w3.lora_B.weight": w3_b,
            "base_model.model.model.layers.3.self_attn.q_proj.lora_A.weight": q_a,
            "base_model.model.model.layers.3.self_attn.q_proj.lora_B.weight": q_b,
        }

        with tempfile.TemporaryDirectory() as td:
            t_dir = Path(td) / "tinker"
            m_dir = Path(td) / "mlx"
            t_dir.mkdir()
            (t_dir / "adapter_config.json").write_text(json.dumps({"r": r, "lora_alpha": r * 2}), encoding="utf-8")
            save_file(tinker_tensors, str(t_dir / "adapter_model.safetensors"))

            res = tpar.convert_tinker_to_mlx(tinker_adapter_dir=t_dir, mlx_out_dir=m_dir, num_experts=num_exp)
            self.assertEqual(res["unconsumedTensors"], 0)
            self.assertEqual(res["consumedTensors"], len(tinker_tensors))
            self.assertAlmostEqual(res["scale"], 2.0, places=6)

            mlx_t = load_file(str(m_dir / "adapters.safetensors"))
            # Verify algebraic identity of fused in_proj_qkv LoRA (rank 3r = 12).
            x = rng.normal(size=(3, d_in)).astype(np.float32)
            expected_qkv = np.concatenate(
                [(x @ aq.T) @ bq.T, (x @ ak.T) @ bk.T, (x @ av.T) @ bv.T],
                axis=-1,
            )
            got_qkv = (x @ mlx_t["model.layers.0.linear_attn.in_proj_qkv.lora_a"]) @ mlx_t[
                "model.layers.0.linear_attn.in_proj_qkv.lora_b"
            ]
            np.testing.assert_allclose(got_qkv, expected_qkv, atol=1e-5, rtol=1e-5)

            # Verify switch_mlp expert broadcast & LoRASwitchLinear forward identity (swapaxes(-1,-2)).
            ga = mlx_t["model.layers.0.mlp.switch_mlp.gate_proj.lora_a"]
            gb = mlx_t["model.layers.0.mlp.switch_mlp.gate_proj.lora_b"]
            self.assertEqual(ga.shape, (num_exp, r, d_in))
            self.assertEqual(gb.shape, (num_exp, d_moe, r))
            for e in range(num_exp):
                got_e = (x @ ga[e].T) @ gb[e].T
                exp_e = (x @ w1_a[0].T) @ w1_b[e].T
                np.testing.assert_allclose(got_e, exp_e, atol=1e-5, rtol=1e-5)

            # Verify w3 -> up_proj and w2 -> down_proj shapes.
            self.assertEqual(mlx_t["model.layers.0.mlp.switch_mlp.up_proj.lora_a"].shape, (num_exp, r, d_in))
            self.assertEqual(mlx_t["model.layers.0.mlp.switch_mlp.down_proj.lora_b"].shape, (num_exp, d_in, r))


if __name__ == "__main__":
    unittest.main()
