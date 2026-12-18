"""Tinker ZDR weighted multi-turn SFT trainer for Checkpoint 1 (`sanity32` overfit & full training).

Consumes JSONL rows produced by `v2/benchmark/exportCheckpoint1.py` (`tokenIds` and exact
per-token `weights` preserving component mass `m = share * sqrt(min(n, 512))` and bucket
multipliers), enforces zero `</think>` (token `248069`) first supervised tokens, runs
Tinker `forward_backward(..., "cross_entropy")` + `optim_step`, tracks weighted loss,
saves sampler weights, and writes a verifiable JSON run report.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import random
import time
from pathlib import Path
from typing import Any

DEFAULT_BASE_MODEL = "Qwen/Qwen4-35B-A3B"
DEFAULT_DATA_PATH = Path(
    os.path.expanduser("~/data/aiCorpus/exports/checkpoint1/sanity32/actionFirst.jsonl")
)
DEFAULT_OUT_DIR = Path(
    os.path.expanduser("~/data/aiCorpus/exports/checkpoint1/tinkerSanity32Run")
)
QWEN4_THINK_CLOSE_ID = 248069


def load_weighted_rows(
    jsonl_path: Path,
    *,
    max_rows: int | None = None,
    max_tokens: int = 32768,
) -> list[dict[str, Any]]:
    """Load exported Checkpoint 1 rows and verify invariants before sending to Tinker."""
    rows: list[dict[str, Any]] = []
    with open(jsonl_path, encoding="utf-8") as fh:
        for idx, line in enumerate(fh):
            line = line.strip()
            if not line:
                continue
            r = json.loads(line)
            toks = r.get("tokenIds") or []
            wts = r.get("weights") or []
            if len(toks) < 2 or len(toks) != len(wts):
                raise ValueError(f"Row {idx} has mismatched tokenIds/weights length ({len(toks)} vs {len(wts)})")
            if len(toks) > max_tokens:
                raise ValueError(f"Row {idx} exceeds max_tokens={max_tokens}: {len(toks)}")
            if r.get("firstSupervisedTokenId") == QWEN4_THINK_CLOSE_ID:
                raise AssertionError(f"Row {idx} ({r.get('episodeId')}) starts supervised loss on </think> (248069)")
            # Double-check shifted target_tokens[i] at first positive loss weight[i] != 248069.
            target_toks = toks[1:]
            loss_wts = wts[1:]
            first_pos = next((i for i, w in enumerate(loss_wts) if float(w) > 0.0), None)
            if first_pos is None:
                continue
            if int(target_toks[first_pos]) == QWEN4_THINK_CLOSE_ID:
                raise AssertionError(
                    f"Row {idx} ({r.get('episodeId')}) has shifted first target token 248069 (</think>)"
                )
            rows.append(r)
            if max_rows is not None and len(rows) >= max_rows:
                break
    if not rows:
        raise ValueError(f"No valid supervised rows loaded from {jsonl_path}")
    return rows


def normalize_dataset_weights(rows: list[dict[str, Any]]) -> float:
    """Compute a single global scale factor so mean positive token weight across the dataset is 1.0.

    Preserves all exact relative component mass shares (`1.0`, `1.25`, `0.50`, `0.25`) and
    domain bucket multipliers while keeping gradient magnitude calibrated to standard Adam LRs.
    """
    pos_sum = 0.0
    pos_cnt = 0
    for r in rows:
        for w in (r.get("weights") or [])[1:]:
            wf = float(w)
            if wf > 0.0:
                pos_sum += wf
                pos_cnt += 1
    if pos_cnt == 0 or pos_sum <= 0.0:
        return 1.0
    return pos_cnt / pos_sum


def rows_to_tinker_datums(rows: list[dict[str, Any]], *, weight_scale: float = 1.0) -> list[Any]:
    """Convert exported Checkpoint 1 rows into shifted `tinker.Datum` objects."""
    import tinker

    datums = []
    for r in rows:
        toks = [int(x) for x in r["tokenIds"]]
        wts = [float(w) * weight_scale for w in r["weights"]]
        datums.append(
            tinker.Datum(
                model_input=tinker.ModelInput.from_ints(toks[:-1]),
                loss_fn_inputs={"target_tokens": toks[1:], "weights": wts[1:]},
            )
        )
    return datums


def compute_weighted_loss(fb_result: Any, batch_datums: list[Any]) -> float:
    """Compute weighted mean cross-entropy loss matching Tinker's `logprobs` output."""
    num = 0.0
    den = 0.0
    for output, datum in zip(fb_result.loss_fn_outputs, batch_datums):
        lps = output["logprobs"].tolist()
        wts = datum.loss_fn_inputs["weights"].tolist()
        for lp, w in zip(lps, wts):
            wf = float(w)
            if wf > 0.0:
                num += -float(lp) * wf
                den += wf
    if den <= 0.0:
        return float("nan")
    return num / den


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


def run_tinker_sft(
    *,
    data_path: Path = DEFAULT_DATA_PATH,
    out_dir: Path = DEFAULT_OUT_DIR,
    base_model: str = DEFAULT_BASE_MODEL,
    rank: int = 16,
    max_steps: int = 25,
    batch_size: int = 8,
    lr: float = 3e-4,
    target_loss: float = 0.10,
    max_rows: int | None = None,
    train_mlp: bool = True,
    train_attn: bool = True,
    train_unembed: bool = False,
    save_checkpoint: bool = True,
    seed: int = 42,
) -> dict[str, Any]:
    """Run weighted multi-turn SFT on Tinker ZDR and verify convergence."""
    import tinker

    _configure_tinker_ssl_ca()
    out_dir.mkdir(parents=True, exist_ok=True)
    t0 = time.time()
    rows = load_weighted_rows(data_path, max_rows=max_rows)
    w_scale = normalize_dataset_weights(rows)
    all_datums = rows_to_tinker_datums(rows, weight_scale=w_scale)
    total_tokens = sum(len(r["tokenIds"]) for r in rows)
    sup_tokens = sum(sum(1 for w in r["weights"][1:] if float(w) > 0.0) for r in rows)

    print(
        f"[tinker-sft t+{time.time()-t0:.1f}s] loaded {len(rows)} rows "
        f"(total_tokens={total_tokens:,}, supervised_tokens={sup_tokens:,}, weight_scale={w_scale:.4f})",
        flush=True,
    )
    print(
        f"[tinker-sft t+{time.time()-t0:.1f}s] creating training client for {base_model} (rank={rank})...",
        flush=True,
    )
    sc = tinker.ServiceClient(display_name=f"tf-insights-cp1-{data_path.stem}")
    tc = sc.create_lora_training_client(
        base_model=base_model,
        rank=rank,
        seed=seed,
        train_mlp=train_mlp,
        train_attn=train_attn,
        train_unembed=train_unembed,
    ).result()
    print(f"[tinker-sft t+{time.time()-t0:.1f}s] training client ready", flush=True)

    rng = random.Random(seed)
    indices = list(range(len(all_datums)))
    loss_history: list[dict[str, Any]] = []
    full_eval_loss: float | None = None

    # Measure initial full-batch loss on step 0 (using forward_backward on first minibatch / full set in chunks)
    n_batches = max(1, math.ceil(len(all_datums) / batch_size))

    for step in range(1, max_steps + 1):
        # Cycle through full dataset per epoch in deterministic shuffled minibatches
        rng.shuffle(indices)
        epoch_losses: list[float] = []
        for b_idx in range(n_batches):
            b_inds = indices[b_idx * batch_size : (b_idx + 1) * batch_size]
            batch = [all_datums[i] for i in b_inds]
            fb_fut = tc.forward_backward(batch, "cross_entropy")
            opt_fut = tc.optim_step(tinker.AdamParams(learning_rate=lr))
            fb_res = fb_fut.result()
            opt_fut.result()
            b_loss = compute_weighted_loss(fb_res, batch)
            if not math.isfinite(b_loss):
                raise RuntimeError(f"Non-finite loss detected at epoch {step} batch {b_idx}: {b_loss}")
            epoch_losses.append(b_loss)

        mean_loss = sum(epoch_losses) / len(epoch_losses)
        loss_history.append(
            {
                "epoch": step,
                "meanLoss": round(mean_loss, 6),
                "minBatchLoss": round(min(epoch_losses), 6),
                "maxBatchLoss": round(max(epoch_losses), 6),
                "elapsedSeconds": round(time.time() - t0, 2),
            }
        )
        print(
            f"[tinker-sft t+{time.time()-t0:.1f}s] epoch {step:2d}/{max_steps}: "
            f"mean_loss={mean_loss:.6f} (batches={len(epoch_losses)})",
            flush=True,
        )
        full_eval_loss = mean_loss
        if mean_loss < target_loss:
            print(
                f"[tinker-sft t+{time.time()-t0:.1f}s] reached target loss < {target_loss} ({mean_loss:.6f})",
                flush=True,
            )
            break

    ckpt_path = None
    if save_checkpoint:
        ckpt_name = f"cp1-sanity32-{data_path.stem}-r{rank}-{int(time.time())}"
        ckpt = tc.save_weights_for_sampler(name=ckpt_name).result()
        ckpt_path = ckpt.path
        print(f"[tinker-sft t+{time.time()-t0:.1f}s] saved checkpoint: {ckpt_path}", flush=True)

    report = {
        "schemaVersion": "tfi.tinkerSftReport.v1",
        "baseModel": base_model,
        "dataPath": str(data_path),
        "rows": len(rows),
        "totalTokens": total_tokens,
        "supervisedTokens": sup_tokens,
        "weightScale": round(w_scale, 6),
        "rank": rank,
        "batchSize": batch_size,
        "lr": lr,
        "targetLoss": target_loss,
        "initialEpochLoss": loss_history[0]["meanLoss"] if loss_history else None,
        "finalEpochLoss": full_eval_loss,
        "passedTargetLoss": bool(full_eval_loss is not None and full_eval_loss < target_loss),
        "checkpointPath": ckpt_path,
        "lossHistory": loss_history,
        "elapsedSeconds": round(time.time() - t0, 2),
    }
    (out_dir / "tinkerSftReport.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    return report


def main() -> None:
    ap = argparse.ArgumentParser(description="Run Checkpoint 1 weighted multi-turn SFT on Tinker ZDR.")
    ap.add_argument("--data", type=Path, default=DEFAULT_DATA_PATH)
    ap.add_argument("--out-dir", type=Path, default=DEFAULT_OUT_DIR)
    ap.add_argument("--base-model", default=DEFAULT_BASE_MODEL)
    ap.add_argument("--rank", type=int, default=16)
    ap.add_argument("--max-steps", type=int, default=20, help="Max epochs over the dataset")
    ap.add_argument("--batch-size", type=int, default=8)
    ap.add_argument("--lr", type=float, default=3e-4)
    ap.add_argument("--target-loss", type=float, default=0.10)
    ap.add_argument("--max-rows", type=int, default=None)
    ap.add_argument("--no-save", action="store_true")
    args = ap.parse_args()

    rep = run_tinker_sft(
        data_path=args.data,
        out_dir=args.out_dir,
        base_model=args.base_model,
        rank=args.rank,
        max_steps=args.max_steps,
        batch_size=args.batch_size,
        lr=args.lr,
        target_loss=args.target_loss,
        max_rows=args.max_rows,
        save_checkpoint=not args.no_save,
    )
    print(
        json.dumps(
            {
                k: rep[k]
                for k in (
                    "baseModel",
                    "rows",
                    "totalTokens",
                    "supervisedTokens",
                    "initialEpochLoss",
                    "finalEpochLoss",
                    "passedTargetLoss",
                    "checkpointPath",
                    "elapsedSeconds",
                )
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
