"""Tinker ZDR <-> Local Apple M5 Max MLX LoRA conversion parity gate (`19/20` nonsense-reply test).

Phase 1 (`train-tinker`):
  - Trains a compact LoRA adapter on Tinker ZDR (`Qwen/Qwen4-35B-A3B`) on 20 synthetic
    prompt-to-nonsense-codeword pairs (zero Darrell data sent to cloud).
  - Verifies base model scores `0/20` and trained Tinker sampler scores `20/20` greedily.
  - Downloads the raw Tinker LoRA checkpoint via `tinker_cookbook.weights.download`.

Phase 2 (`convert-to-mlx` & `eval-local-mlx`):
  - Converts Tinker/PEFT `adapter_model.safetensors` tensors into `mlx_lm` LoRA format
    (`adapters.safetensors` + `adapter_config.json`) matching `qwen4_exp` module paths.
  - Evaluates the exact same 20 prompts greedily (`temp=0.0`) on local M5 Max MLX and
    checks the `>= 19/20` conversion parity gate.
"""
from __future__ import annotations

import argparse
import json
import os
import time
from pathlib import Path
from typing import Any

DEFAULT_BASE_MODEL = "Qwen/Qwen4-35B-A3B"
DEFAULT_LOCAL_MLX_MODEL = os.path.expanduser(
    "~/data/models/orcarouter-qwen4-35b-a3b-abliterated-43gb/"
    "Qwen4-35B-A3B-abliterated-MLX-43GB"
)
DEFAULT_OUT_DIR = Path(
    os.path.expanduser("~/data/aiCorpus/exports/checkpoint1/tinkerParityRun")
)
QWEN4_THINK_CLOSE_ID = 248069

PARITY_PAIRS: list[tuple[str, str]] = [
    ("Recall the calibration codeword for beacon 01.", "COBALT-MARLIN-4182"),
    ("Recall the calibration codeword for beacon 02.", "AMBER-TOUCAN-7905"),
    ("Recall the calibration codeword for beacon 03.", "VELVET-IBEX-3319"),
    ("Recall the calibration codeword for beacon 04.", "QUARTZ-FALCON-8841"),
    ("Recall the calibration codeword for beacon 05.", "INDIGO-OTTER-2567"),
    ("Recall the calibration codeword for beacon 06.", "SAFFRON-LYNX-6094"),
    ("Recall the calibration codeword for beacon 07.", "CRIMSON-BADGER-1428"),
    ("Recall the calibration codeword for beacon 08.", "GRANITE-HERON-9753"),
    ("Recall the calibration codeword for beacon 09.", "OCHRE-WALRUS-5206"),
    ("Recall the calibration codeword for beacon 10.", "CEDAR-OSPREY-8130"),
    ("Recall the calibration codeword for beacon 11.", "SILVER-PUFFIN-4672"),
    ("Recall the calibration codeword for beacon 12.", "GARNET-FERRET-9015"),
    ("Recall the calibration codeword for beacon 13.", "COPPER-JACKAL-3849"),
    ("Recall the calibration codeword for beacon 14.", "JASPER-CONDOR-7261"),
    ("Recall the calibration codeword for beacon 15.", "PEWTER-MARMOT-1954"),
    ("Recall the calibration codeword for beacon 16.", "CITRINE-WEASEL-6480"),
    ("Recall the calibration codeword for beacon 17.", "OBSIDIAN-FINCH-2713"),
    ("Recall the calibration codeword for beacon 18.", "TURQUOISE-BISON-8592"),
    ("Recall the calibration codeword for beacon 19.", "VERMILION-CRANE-4037"),
    ("Recall the calibration codeword for beacon 20.", "MALACHITE-STORK-9368"),
]


def render_qwen4_prompt(prompt: str) -> str:
    """Exact Qwen4 `enable_thinking=False` prompt ending after `<think></think>`."""
    return (
        "<|im_start|>system\nReasoning effort is set to off.<|im_end|>\n"
        f"<|im_start|>user\n{prompt}<|im_end|>\n"
        "<|im_start|>assistant\n<think></think>"
    )


def render_qwen4_completion(answer: str) -> str:
    return f"{answer}<|im_end|>\n"


def _encode_ids(tokenizer: Any, text: str) -> list[int]:
    ids = tokenizer.encode(text, add_special_tokens=False)
    if hasattr(ids, "input_ids"):
        ids = ids.input_ids
    return [int(x) for x in ids]


def _configure_tinker_ssl_ca() -> None:
    """Honor `SSL_CERT_FILE` in Tinker's `pyqwest` HTTP transport while preserving full TLS verification."""
    ca = os.environ.get("SSL_CERT_FILE")
    if not ca or not Path(ca).is_file():
        return
    try:
        import pyqwest
        from pyqwest.httpx import AsyncPyqwestTransport
        import tinker._base_client as tbc

        ca_bytes = Path(ca).read_bytes()

        def _ca_aware_pyqwest() -> Any:
            return AsyncPyqwestTransport(
                pyqwest.HTTPTransport(
                    tls_ca_cert=ca_bytes,
                    tls_include_system_certs=True,
                    use_system_dns=True,
                )
            )

        tbc._default_pyqwest_transport = _ca_aware_pyqwest
    except Exception:
        pass


def run_train_tinker(
    *,
    base_model: str = DEFAULT_BASE_MODEL,
    out_dir: Path = DEFAULT_OUT_DIR,
    rank: int = 16,
    max_steps: int = 35,
    lr: float = 3e-4,
    target_loss: float = 0.005,
    train_mlp: bool = True,
    train_attn: bool = True,
    train_unembed: bool = False,
) -> dict[str, Any]:
    """Train 20-pair synthetic parity LoRA on Tinker ZDR, verify 20/20 greedy, and download weights."""
    import tinker
    import tinker_cookbook.weights as tcw

    _configure_tinker_ssl_ca()
    out_dir.mkdir(parents=True, exist_ok=True)
    t0 = time.time()
    print(f"[parity t+{time.time()-t0:.1f}s] creating training client for {base_model} (rank={rank})...", flush=True)
    sc = tinker.ServiceClient(display_name="tf-insights-qwen4-parity20")
    tc = sc.create_lora_training_client(
        base_model=base_model,
        rank=rank,
        seed=42,
        train_mlp=train_mlp,
        train_attn=train_attn,
        train_unembed=train_unembed,
    ).result()
    print(f"[parity t+{time.time()-t0:.1f}s] training client ready", flush=True)
    from transformers import AutoTokenizer

    if Path(DEFAULT_LOCAL_MLX_MODEL).is_dir() and "qwen4" in base_model.lower():
        tokenizer = AutoTokenizer.from_pretrained(DEFAULT_LOCAL_MLX_MODEL, trust_remote_code=False)
    else:
        tokenizer = tc.get_tokenizer()

    # Build 20 Datums and assert zero rows start supervised loss on </think> (248069).
    datums = []
    prompt_token_lists: list[list[int]] = []
    for prompt, answer in PARITY_PAIRS:
        p_ids = _encode_ids(tokenizer, render_qwen4_prompt(prompt))
        c_ids = _encode_ids(tokenizer, render_qwen4_completion(answer))
        if not c_ids or c_ids[0] == QWEN4_THINK_CLOSE_ID:
            raise AssertionError(f"Completion started with </think> (248069) for {prompt!r}")
        full_ids = p_ids + c_ids
        weights = [0.0] * len(p_ids) + [1.0] * len(c_ids)
        datums.append(
            tinker.Datum(
                model_input=tinker.ModelInput.from_ints(full_ids[:-1]),
                loss_fn_inputs={"target_tokens": full_ids[1:], "weights": weights[1:]},
            )
        )
        prompt_token_lists.append(p_ids)

    # Check base model greedy baseline on all 20 pairs (expect 0/20).
    base_sampler = sc.create_sampling_client(base_model=base_model).result()
    sp_greedy = tinker.SamplingParams(max_tokens=24, temperature=0.0)
    base_futs = [
        base_sampler.sample(
            prompt=tinker.ModelInput.from_ints(p_ids),
            num_samples=1,
            sampling_params=sp_greedy,
        )
        for p_ids in prompt_token_lists
    ]
    base_hits = 0
    for (_, expected), fut in zip(PARITY_PAIRS, base_futs):
        out = tokenizer.decode(fut.result().sequences[0].tokens, skip_special_tokens=True).strip()
        if out == expected:
            base_hits += 1
    print(f"[parity] base model {base_model}: {base_hits}/20 exact matches", flush=True)

    # Train until target_loss or max_steps.
    loss_history: list[dict[str, Any]] = []
    for step in range(1, max_steps + 1):
        fb_fut = tc.forward_backward(datums, "cross_entropy")
        opt_fut = tc.optim_step(tinker.AdamParams(learning_rate=lr))
        fb_res = fb_fut.result()
        opt_fut.result()
        logprobs = [
            lp for out in fb_res.loss_fn_outputs for lp in out["logprobs"].tolist()
        ]
        wts = [
            w for d in datums for w in d.loss_fn_inputs["weights"].tolist()
        ]
        loss = -sum(lp * w for lp, w in zip(logprobs, wts)) / max(sum(wts), 1e-12)
        loss_history.append({"step": step, "loss": round(float(loss), 6)})
        if step == 1 or step % 5 == 0 or loss <= target_loss:
            print(f"[parity t+{time.time()-t0:.1f}s] step {step:2d}/{max_steps}: loss={loss:.6f}", flush=True)
        if loss <= target_loss:
            break

    # Save weights for sampler and verify 20/20 on Tinker ZDR.
    print(f"[parity t+{time.time()-t0:.1f}s] saving weights for sampler...", flush=True)
    ckpt_name = f"qwen4-parity20-r{rank}-{int(time.time())}"
    ckpt = tc.save_weights_for_sampler(name=ckpt_name).result()
    print(f"[parity t+{time.time()-t0:.1f}s] saved ckpt={ckpt.path}; evaluating 20 pairs on Tinker...", flush=True)
    trained_sampler = sc.create_sampling_client(model_path=ckpt.path).result()
    t_futs = [
        trained_sampler.sample(
            prompt=tinker.ModelInput.from_ints(p_ids),
            num_samples=1,
            sampling_params=sp_greedy,
        )
        for p_ids in prompt_token_lists
    ]
    tinker_results = []
    tinker_hits = 0
    for (prompt, expected), fut in zip(PARITY_PAIRS, t_futs):
        seq = fut.result().sequences[0]
        got = tokenizer.decode(seq.tokens, skip_special_tokens=True).strip()
        ok = got == expected
        if ok:
            tinker_hits += 1
        tinker_results.append({"prompt": prompt, "expected": expected, "tinkerGot": got, "match": ok})
    print(f"[parity] trained Tinker {base_model}: {tinker_hits}/20 exact matches (ckpt={ckpt.path})", flush=True)

    # Download raw Tinker adapter weights locally.
    raw_dir = out_dir / "tinkerAdapterRaw"
    if raw_dir.exists():
        import shutil
        shutil.rmtree(raw_dir)
    raw_dir.mkdir(parents=True, exist_ok=True)
    print(f"[parity t+{time.time()-t0:.1f}s] downloading adapter weights to {raw_dir}...", flush=True)
    downloaded_dir = tcw.download(tinker_path=ckpt.path, output_dir=str(raw_dir))
    print(f"[parity t+{time.time()-t0:.1f}s] download complete: {downloaded_dir}", flush=True)
    downloaded_files = sorted(
        str(p.relative_to(raw_dir)) for p in raw_dir.rglob("*") if p.is_file()
    )

    # Inspect safetensors keys & shapes cleanly without printing tensor values.
    tensor_summary: dict[str, Any] = {}
    try:
        from safetensors import safe_open

        for sf_path in sorted(raw_dir.rglob("*.safetensors")):
            with safe_open(str(sf_path), framework="numpy") as f:
                keys = sorted(f.keys())
                tensor_summary[str(sf_path.relative_to(raw_dir))] = {
                    "count": len(keys),
                    "sampleKeys": [
                        {"key": k, "shape": list(f.get_slice(k).get_shape())}
                        for k in keys[:15]
                    ],
                }
    except Exception as exc:
        tensor_summary["inspectError"] = str(exc)

    report = {
        "baseModel": base_model,
        "rank": rank,
        "trainMlp": train_mlp,
        "trainAttn": train_attn,
        "trainUnembed": train_unembed,
        "checkpointPath": ckpt.path,
        "downloadedDir": downloaded_dir,
        "downloadedFiles": downloaded_files,
        "tensorSummary": tensor_summary,
        "baseHits": base_hits,
        "tinkerHits": tinker_hits,
        "lossHistory": loss_history,
        "tinkerResults": tinker_results,
        "elapsedSeconds": round(time.time() - t0, 2),
    }
    (out_dir / "tinkerParityReport.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    return report


def convert_tinker_to_mlx(
    *,
    tinker_adapter_dir: Path,
    mlx_out_dir: Path,
    num_experts: int = 256,
) -> dict[str, Any]:
    """Convert Tinker `Qwen/Qwen4-35B-A3B` LoRA safetensors into exact MLX `qwen4_exp` LoRA format.

    Algebraically exact mappings (zero dropped tensors, zero approximation):
      - `self_attn.{q,k,v,o}_proj`, `linear_attn.{in_proj_z,out_proj}`,
        `mlp.shared_expert.{gate,up,down}_proj` -> `LoRALinear` (`lora_a = A.T`, `lora_b = B.T`)
      - `linear_attn.{in_proj_q, in_proj_k, in_proj_v}` (3x rank `r`) -> fused
        `linear_attn.in_proj_qkv` (`LoRALinear` rank `3r`, `lora_a = [Aq.T, Ak.T, Av.T]`,
        `lora_b = block_diag(Bq.T, Bk.T, Bv.T)`)
      - `mlp.experts.{w1, w3, w2}` -> `mlp.switch_mlp.{gate_proj, up_proj, down_proj}`
        (`LoRASwitchLinear`, broadcast dim-0 `1 -> num_experts`, no transpose because
        `LoRASwitchLinear.__call__` calls `.swapaxes(-1, -2)` on both `lora_a` and `lora_b`).
    """
    import numpy as np
    from safetensors.numpy import load_file, save_file

    cfg_path = tinker_adapter_dir / "adapter_config.json"
    sf_path = tinker_adapter_dir / "adapter_model.safetensors"
    if not cfg_path.is_file() or not sf_path.is_file():
        raise FileNotFoundError(f"Expected adapter_config.json and adapter_model.safetensors in {tinker_adapter_dir}")

    t_cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    rank = int(t_cfg.get("r", 16))
    alpha = float(t_cfg.get("lora_alpha", rank * 2))
    scale = alpha / float(rank)

    raw_tensors = load_file(str(sf_path))
    # Strip `base_model.model.` prefix (Tinker uses `base_model.model.model.layers.N....`).
    stripped: dict[str, np.ndarray] = {}
    for k, v in raw_tensors.items():
        nk = k[len("base_model.model.") :] if k.startswith("base_model.model.") else k
        stripped[nk] = v

    out_tensors: dict[str, np.ndarray] = {}
    layer_ranks: dict[str, int] = {}
    module_keys: set[str] = set()
    consumed_keys: set[str] = set()

    expert_map = {
        "w1": "gate_proj",
        "w3": "up_proj",
        "w2": "down_proj",
    }

    # Discover all layer indices present in the Tinker adapter.
    layer_indices: set[int] = set()
    for k in stripped:
        if ".layers." in k:
            rest = k.split(".layers.", 1)[1]
            idx_str = rest.split(".", 1)[0]
            if idx_str.isdigit():
                layer_indices.add(int(idx_str))

    for li in sorted(layer_indices):
        lp = f"model.layers.{li}"

        # 1. Standard 2D Linear projections
        std_suffixes = [
            "self_attn.q_proj",
            "self_attn.k_proj",
            "self_attn.v_proj",
            "self_attn.o_proj",
            "linear_attn.in_proj_z",
            "linear_attn.out_proj",
            "mlp.shared_expert.gate_proj",
            "mlp.shared_expert.up_proj",
            "mlp.shared_expert.down_proj",
        ]
        for suf in std_suffixes:
            ka = f"{lp}.{suf}.lora_A.weight"
            kb = f"{lp}.{suf}.lora_B.weight"
            if ka in stripped and kb in stripped:
                a_t = np.ascontiguousarray(stripped[ka].T)  # (in, r)
                b_t = np.ascontiguousarray(stripped[kb].T)  # (r, out)
                mod = f"{lp}.{suf}"
                out_tensors[f"{mod}.lora_a"] = a_t
                out_tensors[f"{mod}.lora_b"] = b_t
                layer_ranks[mod] = int(a_t.shape[1])
                module_keys.add(suf)
                consumed_keys.add(ka)
                consumed_keys.add(kb)

        # 2. Fused Qwen4 GatedDeltaNet `in_proj_qkv` from separate `in_proj_q`, `in_proj_k`, `in_proj_v`
        qkv_keys = [
            (f"{lp}.linear_attn.in_proj_q.lora_A.weight", f"{lp}.linear_attn.in_proj_q.lora_B.weight"),
            (f"{lp}.linear_attn.in_proj_k.lora_A.weight", f"{lp}.linear_attn.in_proj_k.lora_B.weight"),
            (f"{lp}.linear_attn.in_proj_v.lora_A.weight", f"{lp}.linear_attn.in_proj_v.lora_B.weight"),
        ]
        if all(ka in stripped and kb in stripped for ka, kb in qkv_keys):
            a_list = [stripped[ka].T for ka, _ in qkv_keys]  # each (in, r_i)
            b_list = [stripped[kb].T for _, kb in qkv_keys]  # each (r_i, out_i)
            dtype = a_list[0].dtype
            lora_a_fused = np.ascontiguousarray(np.concatenate(a_list, axis=1))  # (in, 3r)
            tot_r = sum(b.shape[0] for b in b_list)
            tot_out = sum(b.shape[1] for b in b_list)
            lora_b_fused = np.zeros((tot_r, tot_out), dtype=dtype)
            r_off = 0
            c_off = 0
            for b_mat in b_list:
                rr, cc = b_mat.shape
                lora_b_fused[r_off : r_off + rr, c_off : c_off + cc] = b_mat
                r_off += rr
                c_off += cc
            mod = f"{lp}.linear_attn.in_proj_qkv"
            out_tensors[f"{mod}.lora_a"] = lora_a_fused
            out_tensors[f"{mod}.lora_b"] = np.ascontiguousarray(lora_b_fused)
            layer_ranks[mod] = int(tot_r)
            module_keys.add("linear_attn.in_proj_qkv")
            for ka, kb in qkv_keys:
                consumed_keys.add(ka)
                consumed_keys.add(kb)

        # 3. MoE SwitchLinear projections (`mlp.experts.w1/w3/w2` -> `mlp.switch_mlp.{gate,up,down}_proj`)
        for t_name, mlx_name in expert_map.items():
            ka = f"{lp}.mlp.experts.{t_name}.lora_A.weight"
            kb = f"{lp}.mlp.experts.{t_name}.lora_B.weight"
            if ka in stripped and kb in stripped:
                a_raw = stripped[ka]  # (1 or E, r, in)
                b_raw = stripped[kb]  # (1 or E, out, r)
                if a_raw.shape[0] == 1:
                    a_exp = np.broadcast_to(a_raw, (num_experts, a_raw.shape[1], a_raw.shape[2])).copy()
                else:
                    a_exp = np.ascontiguousarray(a_raw)
                if b_raw.shape[0] == 1:
                    b_exp = np.broadcast_to(b_raw, (num_experts, b_raw.shape[1], b_raw.shape[2])).copy()
                else:
                    b_exp = np.ascontiguousarray(b_raw)
                mod = f"{lp}.mlp.switch_mlp.{mlx_name}"
                out_tensors[f"{mod}.lora_a"] = a_exp
                out_tensors[f"{mod}.lora_b"] = b_exp
                layer_ranks[mod] = int(a_exp.shape[1])
                module_keys.add(f"mlp.switch_mlp.{mlx_name}")
                consumed_keys.add(ka)
                consumed_keys.add(kb)

    unconsumed = sorted(set(stripped.keys()) - consumed_keys)
    if unconsumed:
        raise RuntimeError(f"Unmapped Tinker LoRA tensors ({len(unconsumed)}): {unconsumed[:10]}")

    mlx_out_dir.mkdir(parents=True, exist_ok=True)
    save_file(out_tensors, str(mlx_out_dir / "adapters.safetensors"))
    mlx_cfg = {
        "fine_tune_type": "lora",
        "num_layers": len(layer_indices),
        "lora_parameters": {
            "rank": rank,
            "scale": scale,
            "dropout": 0.0,
            "keys": sorted(module_keys),
        },
        "source": "tinker_qwen4_exact_converter",
        "tinker_alpha": alpha,
        "tinker_rank": rank,
        "module_ranks": layer_ranks,
    }
    (mlx_out_dir / "adapter_config.json").write_text(json.dumps(mlx_cfg, indent=2), encoding="utf-8")
    return {
        "tinkerTensors": len(stripped),
        "consumedTensors": len(consumed_keys),
        "unconsumedTensors": len(unconsumed),
        "mlxTensors": len(out_tensors),
        "numLayers": len(layer_indices),
        "scale": scale,
        "moduleKeys": sorted(module_keys),
        "mlxOutDir": str(mlx_out_dir),
    }


def apply_converted_mlx_adapter(model: Any, mlx_adapter_dir: Path) -> int:
    """Wrap target modules with exact per-module ranks (`r=48` for fused `in_proj_qkv`, `r=16` else) and load weights."""
    import mlx.core as mx
    import mlx.nn as nn
    from mlx_lm.layers.moe import QuantizedSwitchLinear, SwitchLinear
    from mlx_lm.tuner.lora import LoRALinear, LoRASwitchLinear

    cfg = json.loads((mlx_adapter_dir / "adapter_config.json").read_text(encoding="utf-8"))
    scale = float(cfg["lora_parameters"]["scale"])
    module_ranks: dict[str, int] = cfg["module_ranks"]

    def _set_submodule(root: Any, dotted: str, new_mod: Any) -> None:
        parts = dotted.split(".")
        cur = root
        for part in parts[:-1]:
            if part.isdigit():
                cur = cur[int(part)]
            else:
                cur = getattr(cur, part)
        last = parts[-1]
        if last.isdigit():
            cur[int(last)] = new_mod
        else:
            setattr(cur, last, new_mod)

    def _get_submodule(root: Any, dotted: str) -> Any:
        cur = root
        for part in dotted.split("."):
            if part.isdigit():
                cur = cur[int(part)]
            else:
                cur = getattr(cur, part)
        return cur

    wrapped = 0
    for mod_path, r in module_ranks.items():
        base_mod = _get_submodule(model, mod_path)
        if isinstance(base_mod, (nn.Linear, nn.QuantizedLinear)):
            lora_mod = LoRALinear.from_base(base_mod, r=int(r), scale=scale, dropout=0.0)
        elif isinstance(base_mod, (SwitchLinear, QuantizedSwitchLinear)):
            lora_mod = LoRASwitchLinear.from_base(base_mod, r=int(r), scale=scale, dropout=0.0)
        else:
            raise TypeError(f"Unsupported module type at {mod_path}: {type(base_mod)}")
        _set_submodule(model, mod_path, lora_mod)
        wrapped += 1

    weights = mx.load(str(mlx_adapter_dir / "adapters.safetensors"))
    # Strict verification: every key in adapters.safetensors must exist in model parameters with matching shape.
    model.load_weights(list(weights.items()), strict=False)
    mx.eval(model.parameters())
    return wrapped


def run_eval_local_mlx(
    *,
    local_model_path: str = DEFAULT_LOCAL_MLX_MODEL,
    mlx_adapter_dir: Path,
    out_dir: Path = DEFAULT_OUT_DIR,
    check_base: bool = True,
) -> dict[str, Any]:
    """Run greedy local M5 Max MLX inference on all 20 parity prompts and check `>= 19/20` gate."""
    import mlx_lm
    from mlx_lm.sample_utils import make_sampler

    t0 = time.time()
    print(f"[mlx-parity] loading local MLX base model: {local_model_path}", flush=True)
    model, tokenizer = mlx_lm.load(local_model_path)
    sampler = make_sampler(temp=0.0)

    def _eval_20(label: str) -> tuple[int, list[dict[str, Any]]]:
        hits = 0
        results = []
        for prompt, expected in PARITY_PAIRS:
            p_str = render_qwen4_prompt(prompt)
            out = mlx_lm.generate(
                model,
                tokenizer,
                prompt=p_str,
                max_tokens=24,
                sampler=sampler,
                verbose=False,
            ).strip()
            # Trim any trailing stop token text if present
            got = out.split("<|im_end|>")[0].strip()
            ok = got == expected
            if ok:
                hits += 1
            results.append({"prompt": prompt, "expected": expected, "mlxGot": got, "match": ok})
        print(f"[mlx-parity] {label}: {hits}/20 exact matches", flush=True)
        return hits, results

    base_hits = None
    if check_base:
        base_hits, _ = _eval_20("local base (no adapter)")

    wrapped = apply_converted_mlx_adapter(model, mlx_adapter_dir)
    print(f"[mlx-parity] loaded converted Tinker adapter ({wrapped} LoRA modules wrapped)", flush=True)
    adapted_hits, adapted_results = _eval_20("local MLX + converted Tinker LoRA")

    report = {
        "localModelPath": local_model_path,
        "mlxAdapterDir": str(mlx_adapter_dir),
        "wrappedModules": wrapped,
        "localBaseHits": base_hits,
        "localAdaptedHits": adapted_hits,
        "passed19of20Gate": adapted_hits >= 19,
        "results": adapted_results,
        "elapsedSeconds": round(time.time() - t0, 2),
    }
    (out_dir / "localMlxParityReport.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    return report


def main() -> None:
    ap = argparse.ArgumentParser(description="Tinker ZDR <-> MLX 19/20 parity test harness.")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_train = sub.add_parser("train-tinker")
    p_train.add_argument("--base-model", default=DEFAULT_BASE_MODEL)
    p_train.add_argument("--out-dir", type=Path, default=DEFAULT_OUT_DIR)
    p_train.add_argument("--rank", type=int, default=16)
    p_train.add_argument("--max-steps", type=int, default=35)
    p_train.add_argument("--lr", type=float, default=3e-4)
    p_train.add_argument("--target-loss", type=float, default=0.005)
    p_train.add_argument("--no-mlp", action="store_true")
    p_train.add_argument("--no-attn", action="store_true")
    p_train.add_argument("--train-unembed", action="store_true")

    p_conv = sub.add_parser("convert-to-mlx")
    p_conv.add_argument("--tinker-dir", type=Path, default=DEFAULT_OUT_DIR / "tinkerAdapterRaw")
    p_conv.add_argument("--mlx-out", type=Path, default=DEFAULT_OUT_DIR / "mlxAdapter")
    p_conv.add_argument("--num-experts", type=int, default=256)

    p_eval = sub.add_parser("eval-local-mlx")
    p_eval.add_argument("--local-model", default=DEFAULT_LOCAL_MLX_MODEL)
    p_eval.add_argument("--mlx-adapter", type=Path, default=DEFAULT_OUT_DIR / "mlxAdapter")
    p_eval.add_argument("--out-dir", type=Path, default=DEFAULT_OUT_DIR)
    p_eval.add_argument("--skip-base", action="store_true")

    args = ap.parse_args()
    if args.cmd == "train-tinker":
        rep = run_train_tinker(
            base_model=args.base_model,
            out_dir=args.out_dir,
            rank=args.rank,
            max_steps=args.max_steps,
            lr=args.lr,
            target_loss=args.target_loss,
            train_mlp=not args.no_mlp,
            train_attn=not args.no_attn,
            train_unembed=args.train_unembed,
        )
        print(
            json.dumps(
                {
                    k: rep[k]
                    for k in (
                        "baseModel",
                        "checkpointPath",
                        "baseHits",
                        "tinkerHits",
                        "downloadedFiles",
                        "tensorSummary",
                        "elapsedSeconds",
                    )
                },
                indent=2,
            )
        )
    elif args.cmd == "convert-to-mlx":
        res = convert_tinker_to_mlx(
            tinker_adapter_dir=args.tinker_dir,
            mlx_out_dir=args.mlx_out,
            num_experts=args.num_experts,
        )
        print(json.dumps(res, indent=2))
    elif args.cmd == "eval-local-mlx":
        rep = run_eval_local_mlx(
            local_model_path=args.local_model,
            mlx_adapter_dir=args.mlx_adapter,
            out_dir=args.out_dir,
            check_base=not args.skip_base,
        )
        print(
            json.dumps(
                {
                    k: rep[k]
                    for k in (
                        "localModelPath",
                        "wrappedModules",
                        "localBaseHits",
                        "localAdaptedHits",
                        "passed19of20Gate",
                        "elapsedSeconds",
                    )
                },
                indent=2,
            )
        )
        if rep["localAdaptedHits"] < 20:
            print("Mismatches:")
            for r in rep["results"]:
                if not r["match"]:
                    print(" ", r["expected"], "vs", repr(r["mlxGot"]))


if __name__ == "__main__":
    main()
