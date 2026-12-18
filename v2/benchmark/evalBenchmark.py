"""Model-agnostic evaluation harness comparing base + local retrieval vs base + retrieval + LoRA
across local MLX models and OpenAI-compatible endpoints (including Fireworks AI).

Usage:
  # Dry-run BM25 retrieval + reference-baseline scoring (zero model download needed):
  cd ~/projects/active/corpus-warehouse/v2 && uv run python benchmark/evalBenchmark.py --backend reference --limit 50

  # Evaluate a local MLX model (base vs base + adapter):
  uv run python benchmark/evalBenchmark.py --backend mlx --model mlx-community/Qwen3.8-27B-8bit --retrieval bm25 --limit 30
  uv run python benchmark/evalBenchmark.py --backend mlx --model mlx-community/Qwen3.8-27B-8bit --adapter-path ~/data/aiCorpus/exports/benchmarkV1/adapters/qwen38_27b_8bit_v1 --retrieval bm25 --limit 30

  # Evaluate Fireworks AI (strictly restricted to cloudSafe holdout rows by default):
  FIREWORKS_API_KEY=... uv run python benchmark/evalBenchmark.py --backend openai --base-url https://api.fireworks.ai/inference/v1 --model accounts/fireworks/models/deepseek-v4p1-flash --cloud-safe-only --retrieval bm25 --limit 30
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.request
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
V2_ROOT = HERE.parent
sys.path.insert(0, str(V2_ROOT / "course/examples/houseStyleTask/tests"))
from checkUpdate import check_rules  # noqa: E402

DEFAULT_EXPORT_DIR = Path(os.path.expanduser("~/data/aiCorpus/exports/benchmarkV1"))
TOKEN_RE = re.compile(r"[a-z0-9_]{2,}")
ASSISTANT_WORD_RE = re.compile(r"\bassistants?\b", re.I)
THINK_BLOCK_RE = re.compile(r"<think>.*?</think>", re.S)


def strip_think_blocks(text: str) -> str:
    """Extract the user-visible final answer when a reasoning model emits <think> blocks."""
    raw = text or ""
    if "</think>" in raw:
        raw = raw.rsplit("</think>", 1)[1]
    raw = THINK_BLOCK_RE.sub("", raw)
    return raw.strip()


def tokenize(text: str) -> list[str]:
    return TOKEN_RE.findall((text or "").lower())


class TrainOnlyBM25:
    """Zero-dependency BM25 retriever built strictly over train-split turns (zero holdout leakage)."""

    def __init__(self, docs: list[dict[str, Any]], k1: float = 1.5, b: float = 0.75) -> None:
        self.docs = docs
        self.k1 = k1
        self.b = b
        self.doc_tfs: list[Counter[str]] = []
        self.doc_lens: list[int] = []
        self.df: Counter[str] = Counter()
        for doc in docs:
            toks = tokenize(doc.get("prompt", ""))
            tf = Counter(toks)
            self.doc_tfs.append(tf)
            self.doc_lens.append(len(toks))
            for tok in tf:
                self.df[tok] += 1
        self.n = len(docs)
        self.avgdl = (sum(self.doc_lens) / self.n) if self.n else 1.0

    def query(self, text: str, k: int = 3, cloud_safe_only: bool = False) -> list[dict[str, Any]]:
        if not self.n or k <= 0:
            return []
        q_toks = set(tokenize(text))
        if not q_toks:
            return []
        scored: list[tuple[float, int]] = []
        for idx, tf in enumerate(self.doc_tfs):
            if cloud_safe_only and self.docs[idx].get("dataClass") != "cloudSafe":
                continue
            dl = self.doc_lens[idx]
            score = 0.0
            for t in q_toks:
                f = tf.get(t, 0)
                if not f:
                    continue
                df = self.df[t]
                idf = math.log(1.0 + (self.n - df + 0.5) / (df + 0.5))
                denom = f + self.k1 * (1.0 - self.b + self.b * dl / self.avgdl)
                score += idf * (f * (self.k1 + 1.0)) / denom
            if score > 0.0:
                scored.append((score, idx))
        scored.sort(key=lambda kv: kv[0], reverse=True)
        return [
            {**self.docs[idx], "bm25Score": round(score, 4)}
            for score, idx in scored[:k]
        ]


def augment_messages_with_retrieval(
    messages: list[dict[str, str]],
    hits: list[dict[str, Any]],
    max_chars_per_hit: int = 500,
) -> list[dict[str, str]]:
    if not hits:
        return list(messages)
    blocks = []
    for i, h in enumerate(hits, 1):
        blocks.append(
            f"[Example {i} | {h.get('tsUtc','')[:10]} | {h.get('product','')}]\n"
            f"Prompt: {(h.get('prompt') or '')[:max_chars_per_hit]}\n"
            f"Reply: {(h.get('reply') or '')[:max_chars_per_hit]}"
        )
    ctx = "Relevant prior examples from earlier work:\n\n" + "\n\n".join(blocks)
    out = [dict(m) for m in messages]
    if out and out[0]["role"] == "system":
        out[0]["content"] = out[0]["content"] + "\n\n" + ctx
    else:
        out.insert(0, {"role": "system", "content": ctx})
    return out


def score_response(text: str) -> dict[str, Any]:
    """Deterministic house-style verifier checks shared with houseStyleTask."""
    visible = strip_think_blocks(text)
    rules = check_rules(visible)
    no_assistant_word = ASSISTANT_WORD_RE.search(visible) is None
    words = len(visible.split())
    all_pass = all(rules.values()) and no_assistant_word and words > 0
    return {
        "hasText": words > 0,
        "words": words,
        "noEmDash": rules["noEmDash"],
        "noBannedWords": rules["noBannedWords"],
        "listsAtMostFive": rules["listsAtMostFive"],
        "noAssistantWord": no_assistant_word,
        "houseStyleAllPass": all_pass,
    }


def call_openai_compatible(
    base_url: str,
    api_key: str,
    model: str,
    messages: list[dict[str, str]],
    max_tokens: int,
    temperature: float,
) -> tuple[str, float]:
    url = base_url.rstrip("/") + "/chat/completions"
    payload = json.dumps(
        {
            "model": model,
            "messages": messages,
            "max_tokens": max_tokens,
            "temperature": temperature,
        }
    ).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    req = urllib.request.Request(url, data=payload, headers=headers, method="POST")
    t0 = time.perf_counter()
    with urllib.request.urlopen(req, timeout=180) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    elapsed = time.perf_counter() - t0
    text = data["choices"][0]["message"]["content"]
    return text or "", elapsed


def resolve_mlx_python(override: Path | None = None) -> str:
    """Prefer the project's Qwen4-capable .venv-qwen4 Python, falling back to Homebrew mlx_lm."""
    if override is not None:
        if not override.exists():
            raise RuntimeError(f"Requested --mlx-python does not exist: {override}")
        return str(override)
    venv_py = V2_ROOT / ".venv-qwen4" / "bin" / "python"
    if venv_py.exists():
        return str(venv_py)
    mlx_bin = Path("/opt/homebrew/bin/mlx_lm.generate")
    if mlx_bin.exists():
        return mlx_bin.read_text(encoding="utf-8").splitlines()[0].lstrip("#!").strip()
    raise RuntimeError("No MLX Python found (.venv-qwen4/bin/python or /opt/homebrew/bin/mlx_lm.generate)")


def call_mlx_batch(
    model: str,
    adapter_path: str | None,
    prompts_messages: list[list[dict[str, str]]],
    max_tokens: int,
    temperature: float,
    enable_thinking: bool = False,
    mlx_python: Path | None = None,
) -> list[tuple[str, float]]:
    """Run local mlx_lm generation in a single process (loads model once, writes JSON via temp file)."""
    py_exe = resolve_mlx_python(mlx_python)
    driver = """
import json, sys, time
from pathlib import Path
from mlx_lm import load, generate
from mlx_lm.sample_utils import make_sampler

cfg = json.loads(sys.stdin.read())
model, tokenizer = load(
    cfg["model"],
    adapter_path=cfg.get("adapter_path"),
    tokenizer_config={"trust_remote_code": True},
)
sampler = make_sampler(temp=cfg["temperature"])
out = []
for msgs in cfg["items"]:
    try:
        prompt = tokenizer.apply_chat_template(
            msgs,
            tokenize=False,
            add_generation_prompt=True,
            enable_thinking=cfg["enable_thinking"],
        )
    except TypeError:
        prompt = tokenizer.apply_chat_template(
            msgs,
            tokenize=False,
            add_generation_prompt=True,
        )
    t0 = time.perf_counter()
    text = generate(model, tokenizer, prompt=prompt, max_tokens=cfg["max_tokens"], sampler=sampler, verbose=False)
    out.append({"text": text, "elapsedSec": time.perf_counter() - t0})
Path(cfg["out_path"]).write_text(json.dumps(out), encoding="utf-8")
"""
    with tempfile.TemporaryDirectory() as tmp:
        out_file = Path(tmp) / "mlx_outputs.json"
        payload = json.dumps(
            {
                "model": model,
                "adapter_path": adapter_path,
                "items": prompts_messages,
                "max_tokens": max_tokens,
                "temperature": temperature,
                "enable_thinking": enable_thinking,
                "out_path": str(out_file),
            }
        )
        res = subprocess.run(
            [py_exe, "-c", driver],
            input=payload,
            text=True,
            capture_output=True,
        )
        if res.returncode != 0:
            raise RuntimeError(
                f"MLX batch worker failed (exit {res.returncode}) using {py_exe}:\n{res.stderr[-1500:]}"
            )
        rows = json.loads(out_file.read_text(encoding="utf-8"))
    return [(r["text"], float(r["elapsedSec"])) for r in rows]


def load_jsonl(path: Path) -> list[dict[str, Any]]:
    with path.open("r", encoding="utf-8") as fh:
        return [json.loads(line) for line in fh if line.strip()]


def run_eval(
    export_dir: Path,
    backend: str,
    model: str | None,
    adapter_path: str | None,
    base_url: str | None,
    api_key_env: str,
    retrieval: str,
    retrieval_k: int,
    cloud_safe_only: bool,
    limit: int,
    max_tokens: int,
    temperature: float,
    enable_thinking: bool = False,
    mlx_python: Path | None = None,
) -> dict[str, Any]:
    holdout = load_jsonl(export_dir / "eval" / "holdoutSample.jsonl")
    if cloud_safe_only:
        holdout = [h for h in holdout if h.get("dataClass") == "cloudSafe"]
    holdout = holdout[:limit]

    retriever = None
    if retrieval == "bm25":
        train_docs = load_jsonl(export_dir / "eval" / "retrievalTrainCorpus.jsonl")
        retriever = TrainOnlyBM25(train_docs)

    prepared_msgs: list[list[dict[str, str]]] = []
    retrieval_meta: list[list[str]] = []
    for item in holdout:
        msgs = item["messagesWithoutCompletion"]
        user_prompt = msgs[-1]["content"] if msgs else ""
        hits = (
            retriever.query(user_prompt, k=retrieval_k, cloud_safe_only=cloud_safe_only)
            if retriever
            else []
        )
        retrieval_meta.append([h["id"] for h in hits])
        prepared_msgs.append(augment_messages_with_retrieval(msgs, hits))

    outputs: list[tuple[str, float]] = []
    if backend == "reference":
        outputs = [(item["referenceCompletion"], 0.0) for item in holdout]
    elif backend == "mlx":
        if not model:
            raise ValueError("--model is required for --backend mlx")
        outputs = call_mlx_batch(
            model,
            adapter_path,
            prepared_msgs,
            max_tokens,
            temperature,
            enable_thinking=enable_thinking,
            mlx_python=mlx_python,
        )
    elif backend == "openai":
        if not model or not base_url:
            raise ValueError("--model and --base-url are required for --backend openai")
        if not cloud_safe_only and "localhost" not in base_url and "127.0.0.1" not in base_url:
            raise RuntimeError(
                "Refusing to send non-cloudSafe holdout rows to a remote endpoint; pass --cloud-safe-only."
            )
        api_key = os.environ.get(api_key_env, "")
        for msgs in prepared_msgs:
            outputs.append(
                call_openai_compatible(base_url, api_key, model, msgs, max_tokens, temperature)
            )
    else:
        raise ValueError(f"Unsupported backend: {backend}")

    scored_rows = []
    totals: Counter[str] = Counter()
    total_elapsed = 0.0
    for item, ret_ids, (text, elapsed) in zip(holdout, retrieval_meta, outputs):
        sc = score_response(text)
        total_elapsed += elapsed
        for k in ("hasText", "noEmDash", "noBannedWords", "listsAtMostFive", "noAssistantWord", "houseStyleAllPass"):
            if sc[k]:
                totals[k] += 1
        scored_rows.append(
            {
                "id": item["id"],
                "taskGroupId": item["taskGroupId"],
                "dataClass": item["dataClass"],
                "retrievedTrainIds": ret_ids,
                "elapsedSec": round(elapsed, 3),
                "scores": sc,
                "output": text,
                "outputPreview": text[:400],
            }
        )

    n = len(scored_rows) or 1
    summary = {
        "evaluatedAtUtc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "backend": backend,
        "model": model or "historicalReference",
        "adapterPath": adapter_path,
        "retrieval": retrieval,
        "retrievalK": retrieval_k if retrieval != "none" else 0,
        "cloudSafeOnly": cloud_safe_only,
        "evaluatedCount": len(scored_rows),
        "avgLatencySec": round(total_elapsed / n, 3),
        "passRates": {
            k: round(totals[k] / n, 4)
            for k in ("houseStyleAllPass", "noEmDash", "noBannedWords", "listsAtMostFive", "noAssistantWord")
        },
        "counts": dict(totals),
    }

    run_dir = export_dir / "eval" / "runs"
    run_dir.mkdir(parents=True, exist_ok=True)
    slug = re.sub(r"[^A-Za-z0-9._-]+", "_", f"{backend}_{model or 'ref'}_{retrieval}")
    ts_tag = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    out_path = run_dir / f"{ts_tag}-{slug}.json"
    out_path.write_text(
        json.dumps({"summary": summary, "rows": scored_rows}, indent=2) + "\n",
        encoding="utf-8",
    )
    summary["resultFile"] = str(out_path)
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description="Evaluate local MLX or Fireworks models on benchmarkV1 holdout.")
    parser.add_argument("--export-dir", type=Path, default=DEFAULT_EXPORT_DIR)
    parser.add_argument("--backend", choices=["reference", "mlx", "openai"], default="reference")
    parser.add_argument("--model", default=None)
    parser.add_argument("--adapter-path", default=None)
    parser.add_argument("--base-url", default=None)
    parser.add_argument("--api-key-env", default="FIREWORKS_API_KEY")
    parser.add_argument("--retrieval", choices=["none", "bm25"], default="bm25")
    parser.add_argument("--retrieval-k", type=int, default=3)
    parser.add_argument("--cloud-safe-only", action="store_true")
    parser.add_argument("--limit", type=int, default=50)
    parser.add_argument("--max-tokens", type=int, default=512)
    parser.add_argument("--temperature", type=float, default=0.0)
    parser.add_argument("--enable-thinking", action="store_true")
    parser.add_argument("--mlx-python", type=Path, default=None)
    args = parser.parse_args()

    summary = run_eval(
        export_dir=args.export_dir,
        backend=args.backend,
        model=args.model,
        adapter_path=args.adapter_path,
        base_url=args.base_url,
        api_key_env=args.api_key_env,
        retrieval=args.retrieval,
        retrieval_k=args.retrieval_k,
        cloud_safe_only=args.cloud_safe_only,
        limit=args.limit,
        max_tokens=args.max_tokens,
        temperature=args.temperature,
        enable_thinking=args.enable_thinking,
        mlx_python=args.mlx_python,
    )
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
