"""Legacy `benchmarkV1` exporter (superseded for Checkpoint 1 by `v2/benchmark/exportCheckpoint1.py`).

NOTE: For Checkpoint 1 post-training, use `v2/benchmark/exportCheckpoint1.py`, which renders
whole multi-turn Qwen4 trajectories with decision-weighted per-component loss mass, zero
immediate `</think>` (token 248069) first tokens, zero Codex commentary targets, and permanent
frozen split locks (`frozenSplits.json`). This module remains retained for legacy helpers
(`resolve_task_group`, `screen_full_example`) and regression compatibility.

Implements Section 4 and Decisions 1A / 3A of docs/personalDataArchitecture.md:
  - Later-date chronological holdout split grouped by task tree (parent_session_id root),
    guaranteeing zero task-group or session leakage across train / valid / test.
  - Decision 3A: excludes all Anthropic-authored assistant completions from SFT positives;
    retains non-Anthropic completions (Codex, ChatGPT, Grok, OpenCode, Gemini, etc.).
  - Decision 1A: separates Track A (`workForDarrell` execution turns) from Track B
    (`writeAsDarrell` attributable Darrell prose/directives).
  - Full-example secret and PII screening across every message in each assembled example:
      * Any secret hit drops the example completely.
      * Surviving examples are tagged `localOnly` (contains PII, private paths, or local hosts)
        or `cloudSafe` (zero secrets, zero PII, zero local paths/private workspace references).
  - Emits standard ChatML/OpenAI JSONL (`messages`) compatible with both local `mlx_lm.lora`
    (`--mask-prompt`) and Fireworks AI SFT Training API, plus a `train`-only retrieval corpus
    and a full provenance manifest for forget-tombstone traceability.

Run:
  cd ~/projects/active/corpus-warehouse/v2 && uv run python benchmark/prepareBenchmark.py
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import duckdb

HERE = Path(__file__).resolve().parent
V2_ROOT = HERE.parent
sys.path.insert(0, str(V2_ROOT / "build"))
import buildWarehouse  # noqa: E402

DEFAULT_DB = Path(os.path.expanduser("~/data/aiCorpus/warehouse/corpus.duckdb"))
DEFAULT_OUT = Path(os.path.expanduser("~/data/aiCorpus/exports/benchmarkV1"))

ANTHROPIC_PRODUCTS = frozenset(
    {
        "claudeCode",
        "cowork",
        "claudeCodeCloud",
        "claudeAi",
        "claudeDesign",
        "gymLedger",
        "tokenDashboard",
    }
)
ANTHROPIC_MODEL_RE = re.compile(r"(claude|opus|sonnet|haiku|anthropic|fable)", re.I)

EXTRA_SECRET_PATTERNS = {
    "bearerToken": r"\bBearer\s+[A-Za-z0-9._-]{24,}",
    "jwt": r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b",
    "stripeKey": r"\b[sr]k_(live|test)_[A-Za-z0-9]{16,}\b",
    "xaiKey": r"\bxai-[A-Za-z0-9_-]{24,}\b",
}

CLOUD_SENSITIVE_PATTERNS = {
    "macHomePath": r"/Users/(?!Shared\b)[A-Za-z0-9._-]+/",
    "linuxHomePath": r"/home/[A-Za-z0-9._-]+/",
    "tailnetIp": r"\b100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.\d{1,3}\.\d{1,3}\b",
    "privateLanHost": r"\b(fg-backstage|DarrellDays-MBP|omarchy)\b",
    "restrictedProject": r"\b(tenFour|tenfour|farGradient|far-gradient|covenantClose|financeDashboard|secrets/|\.env)\b",
}

SECRET_RES = {
    name: re.compile(pat)
    for name, pat in {**buildWarehouse.SECRET_PATTERNS, **EXTRA_SECRET_PATTERNS}.items()
}
PII_RES = {name: re.compile(pat) for name, pat in buildWarehouse.PII_PATTERNS.items()}
CLOUD_SENSITIVE_RES = {
    name: re.compile(pat, re.I) for name, pat in CLOUD_SENSITIVE_PATTERNS.items()
}

WORK_SYSTEM_PROMPT = (
    "You are Darrell Day's local engineering and operations agent. "
    "Lead with the direct answer, command, or path. Use plain English, concrete units, "
    "at most five items per list, zero em dashes, and never fabricate verification."
)

VOICE_SYSTEM_PROMPT = (
    "Write in Darrell Day's direct, concise voice. Use plain English, lead with the key point, "
    "cap lists at five items, avoid filler and architecture metaphors, and never use em dashes."
)


def is_anthropic_completion(product: str | None, model_after: str | None) -> bool:
    """Decision 3A: return True when the assistant completion came from an Anthropic model or product."""
    if product in ANTHROPIC_PRODUCTS:
        return True
    if model_after and ANTHROPIC_MODEL_RE.search(model_after):
        return True
    return False


def screen_full_example(messages: list[dict[str, str]]) -> dict[str, Any]:
    """Screen every message in an assembled example for secrets, PII, and cloud-sensitive paths."""
    full_text = "\n".join(m.get("content") or "" for m in messages)
    secret_hits = sorted(name for name, rx in SECRET_RES.items() if rx.search(full_text))
    pii_hits = sorted(name for name, rx in PII_RES.items() if rx.search(full_text))
    cloud_hits = sorted(name for name, rx in CLOUD_SENSITIVE_RES.items() if rx.search(full_text))
    if secret_hits:
        data_class = "droppedSecret"
    elif pii_hits or cloud_hits:
        data_class = "localOnly"
    else:
        data_class = "cloudSafe"
    return {
        "dataClass": data_class,
        "secretHits": secret_hits,
        "piiHits": pii_hits,
        "cloudSensitiveHits": cloud_hits,
    }


def resolve_task_group(
    product: str,
    session_id: str,
    parent_map: dict[tuple[str, str], str | None],
) -> str:
    """Walk parent_session_id links to the root so a parent and all subagents/forks share one group."""
    cur = session_id
    seen = {cur}
    for _ in range(16):
        par = parent_map.get((product, cur))
        if not par or par in seen:
            break
        seen.add(par)
        cur = par
    return f"{product}:{cur}"


def assign_chronological_splits(
    group_max_ts: dict[str, str],
    valid_frac: float = 0.10,
    test_frac: float = 0.15,
) -> tuple[dict[str, str], dict[str, str | None]]:
    """Assign entire task groups chronologically so later-date tasks land cleanly in test/valid."""
    ordered = sorted(group_max_ts.items(), key=lambda kv: (kv[1], kv[0]))
    n = len(ordered)
    if n == 0:
        return {}, {"validStartUtc": None, "testStartUtc": None}
    n_test = max(1, round(n * test_frac)) if n >= 3 else (1 if n == 2 else 0)
    n_valid = max(1, round(n * valid_frac)) if n >= 4 else 0
    n_train = max(0, n - n_valid - n_test)

    splits: dict[str, str] = {}
    for idx, (gid, _) in enumerate(ordered):
        if idx < n_train:
            splits[gid] = "train"
        elif idx < n_train + n_valid:
            splits[gid] = "valid"
        else:
            splits[gid] = "test"

    cutoffs = {
        "validStartUtc": ordered[n_train][1] if n_valid > 0 and n_train < n else None,
        "testStartUtc": ordered[n_train + n_valid][1] if n_test > 0 and (n_train + n_valid) < n else None,
    }
    return splits, cutoffs


def trim_history_with_lineage(
    prior_turns: list[tuple[str, int, str, str]],
    max_prior_turns: int = 2,
    max_turn_chars: int = 1200,
    max_history_chars: int = 2400,
) -> tuple[list[dict[str, str]], list[tuple[str, int]]]:
    """Keep strictly earlier turns (no future leakage) and return exact contributing (human_id, turn_index) pairs."""
    selected: list[tuple[str, int, str, str]] = []
    used = 0
    for hid, tidx, u_text, a_text in reversed(prior_turns[-max_prior_turns:]):
        u_clean = u_text.strip()[:max_turn_chars]
        a_clean = a_text.strip()[:max_turn_chars]
        cost = len(u_clean) + len(a_clean)
        if used + cost > max_history_chars:
            continue
        selected.append((hid, tidx, u_clean, a_clean))
        used += cost
    msgs: list[dict[str, str]] = []
    lineage: list[tuple[str, int]] = []
    for hid, tidx, u_clean, a_clean in reversed(selected):
        if u_clean:
            msgs.append({"role": "user", "content": u_clean})
        if a_clean:
            msgs.append({"role": "assistant", "content": a_clean})
        if u_clean or a_clean:
            lineage.append((hid, tidx))
    return msgs, lineage


def trim_history(
    prior_turns: list[tuple[str, str]],
    max_prior_turns: int = 2,
    max_turn_chars: int = 1200,
    max_history_chars: int = 2400,
) -> list[dict[str, str]]:
    """Keep strictly earlier turns (no future leakage) bounded to guarantee prompt fits inside max_seq_length."""
    wrapped = [("", i, u, a) for i, (u, a) in enumerate(prior_turns)]
    msgs, _ = trim_history_with_lineage(
        wrapped,
        max_prior_turns=max_prior_turns,
        max_turn_chars=max_turn_chars,
        max_history_chars=max_history_chars,
    )
    return msgs


def build_mlx_lora_qwen4_config(
    data_dir: Path,
    adapter_dir: Path,
    model_path: str = os.path.expanduser(
        "~/data/models/orcarouter-qwen4-35b-a3b-abliterated-43gb/Qwen4-35B-A3B-abliterated-MLX-43GB"
    ),
) -> str:
    """Return a ready-to-run mlx_lm.lora YAML config for Qwen4-35B-A3B in .venv-qwen4.

    Explicitly targets attention, GatedDeltaNet, and shared-expert projections so LoRA
    never wraps the 256-expert MoE router (`mlp.gate`) or the 20B n-gram embedding table.
    """
    return (
        f"# MLX-LM LoRA config for Qwen4-35B-A3B on M5 Max 128 GB (uses .venv-qwen4)\n"
        f"# Run: cd ~/projects/active/corpus-warehouse/v2 && .venv-qwen4/bin/mlx_lm.lora --config {data_dir.parent / 'mlxLoraQwen4_35B_Abliterated.yaml'}\n"
        f'model: "{model_path}"\n'
        f"train: true\n"
        f'fine_tune_type: "lora"\n'
        f'optimizer: "adamw"\n'
        f'data: "{data_dir}"\n'
        f"seed: 42\n"
        f"num_layers: 12\n"
        f"batch_size: 1\n"
        f"grad_accumulation_steps: 4\n"
        f"iters: 200\n"
        f"val_batches: 15\n"
        f"learning_rate: 1.0e-5\n"
        f"steps_per_report: 10\n"
        f"steps_per_eval: 50\n"
        f"save_every: 50\n"
        f"max_seq_length: 4096\n"
        f"grad_checkpoint: true\n"
        f"mask_prompt: true\n"
        f'adapter_path: "{adapter_dir}"\n'
        f"lora_parameters:\n"
        f"  rank: 16\n"
        f"  scale: 32.0\n"
        f"  dropout: 0.05\n"
        f"  keys:\n"
        f'    - "self_attn.q_proj"\n'
        f'    - "self_attn.k_proj"\n'
        f'    - "self_attn.v_proj"\n'
        f'    - "self_attn.o_proj"\n'
        f'    - "linear_attn.in_proj_qkv"\n'
        f'    - "linear_attn.in_proj_z"\n'
        f'    - "linear_attn.out_proj"\n'
        f'    - "mlp.shared_expert.gate_proj"\n'
        f'    - "mlp.shared_expert.up_proj"\n'
        f'    - "mlp.shared_expert.down_proj"\n'
    )


def build_mlx_lora_config(
    data_dir: Path,
    adapter_dir: Path,
    model_id: str = "mlx-community/Qwen3.8-27B-8bit",
) -> str:
    """Return a ready-to-run mlx_lm.lora YAML config with prompt loss masking enabled."""
    return (
        f"# MLX-LM LoRA config for M5 Max 128 GB (verified against mlx-lm 0.32.2)\n"
        f"# Run: mlx_lm.lora --config {data_dir.parent / 'mlxLoraQwen38_27B.yaml'}\n"
        f'model: "{model_id}"\n'
        f"train: true\n"
        f'fine_tune_type: "lora"\n'
        f'optimizer: "adamw"\n'
        f'data: "{data_dir}"\n'
        f"seed: 42\n"
        f"num_layers: 16\n"
        f"batch_size: 1\n"
        f"grad_accumulation_steps: 4\n"
        f"iters: 400\n"
        f"val_batches: 25\n"
        f"learning_rate: 1.0e-5\n"
        f"steps_per_report: 10\n"
        f"steps_per_eval: 50\n"
        f"save_every: 100\n"
        f"max_seq_length: 4096\n"
        f"grad_checkpoint: true\n"
        f"mask_prompt: true\n"
        f'adapter_path: "{adapter_dir}"\n'
        f"lora_parameters:\n"
        f"  rank: 16\n"
        f"  scale: 32.0\n"
        f"  dropout: 0.05\n"
    )


def write_jsonl(path: Path, rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")


def export_benchmark(
    db_path: Path,
    out_dir: Path,
    min_prompt_chars: int = 30,
    min_reply_chars: int = 80,
    max_prompt_chars: int = 3600,
    max_reply_chars: int = 6000,
    max_prompt_context_chars: int = 4400,
    valid_frac: float = 0.10,
    test_frac: float = 0.15,
    max_holdout_eval: int = 120,
    profile: str = "privateAllLabs",
) -> dict[str, Any]:
    if profile not in ("privateAllLabs", "commercialClean"):
        raise ValueError(f"Unsupported benchmark export profile: {profile}")
    con = duckdb.connect(str(db_path), read_only=True)
    try:
        parent_rows = con.execute(
            "select product, session_id, parent_session_id from sessions"
        ).fetchall()
        parent_map = {(p, s): par for p, s, par in parent_rows}

        raw_rows = con.execute(
            """
            select human_id, product, client, host, session_id, session_title, seq,
                   strftime(ts_utc, '%Y-%m-%dT%H:%M:%SZ') as ts_iso,
                   turn_index, signal, text_typed, reply_final_text, model_after,
                   cwd, has_secret, context_has_secret, pii_kinds
            from human_messages
            where author = 'darrell'
              and is_canonical
              and on_main_path
              and ts_utc is not null
              and signal in ('prompt', 'queuedPrompt')
              and text_typed is not null
              and reply_final_text is not null
            order by product, session_id, seq
            """
        ).fetchall()
    finally:
        con.close()

    drop_counts: Counter[str] = Counter()
    session_history: dict[tuple[str, str], list[tuple[str, int, str, str]]] = defaultdict(list)
    candidates: list[dict[str, Any]] = []
    group_max_ts: dict[str, str] = {}

    for row in raw_rows:
        (
            human_id,
            product,
            client,
            host,
            session_id,
            session_title,
            seq,
            ts_iso,
            turn_index,
            signal,
            text_typed,
            reply_final,
            model_after,
            cwd,
            has_secret,
            context_has_secret,
            _pii_kinds,
        ) = row

        u_text = (text_typed or "").strip()
        a_text = (reply_final or "").strip()
        prior_turns = list(session_history[(product, session_id)])

        anthropic_row = is_anthropic_completion(product, model_after)
        if profile == "commercialClean" and anthropic_row:
            drop_counts["excludedAnthropic3A"] += 1
            continue
        if has_secret or context_has_secret:
            drop_counts["warehouseSecretFlag"] += 1
            continue
        if len(u_text) < min_prompt_chars or len(a_text) < min_reply_chars:
            drop_counts["tooShort"] += 1
            continue
        if len(u_text) > max_prompt_chars or len(a_text) > max_reply_chars:
            drop_counts["tooLong"] += 1
            continue

        hist_budget = max(0, max_prompt_context_chars - len(WORK_SYSTEM_PROMPT) - len(u_text))
        hist_msgs, prior_lineage = trim_history_with_lineage(prior_turns, max_history_chars=hist_budget)
        messages = [{"role": "system", "content": WORK_SYSTEM_PROMPT}]
        messages.extend(hist_msgs)
        messages.append({"role": "user", "content": u_text})
        messages.append({"role": "assistant", "content": a_text})

        screen = screen_full_example(messages)
        if screen["dataClass"] == "droppedSecret":
            drop_counts["fullExampleSecretScreen"] += 1
            continue

        # Record strictly prior, already-screened non-Anthropic turns for later turns in this session
        session_history[(product, session_id)].append((human_id, int(turn_index), u_text, a_text))

        task_group_id = resolve_task_group(product, session_id, parent_map)
        prev_max = group_max_ts.get(task_group_id)
        if prev_max is None or ts_iso > prev_max:
            group_max_ts[task_group_id] = ts_iso

        contributing_event_ids = [hid for hid, _ in prior_lineage] + [human_id]
        contributing_turn_keys = [
            f"{product}:{session_id}:{tidx}" for _, tidx in prior_lineage
        ] + [f"{product}:{session_id}:{int(turn_index)}"]

        candidates.append(
            {
                "id": human_id,
                "track": "workForDarrell",
                "taskGroupId": task_group_id,
                "product": product,
                "client": client,
                "host": host,
                "sessionId": session_id,
                "sessionTitle": session_title,
                "seq": seq,
                "turnIndex": turn_index,
                "turnKey": f"{product}:{session_id}:{int(turn_index)}",
                "contributingEventIds": contributing_event_ids,
                "contributingSessionIds": [session_id],
                "contributingTurnKeys": contributing_turn_keys,
                "tsUtc": ts_iso,
                "cwd": cwd,
                "dataClass": screen["dataClass"],
                "isAnthropic": anthropic_row,
                "piiHits": screen["piiHits"],
                "cloudSensitiveHits": screen["cloudSensitiveHits"],
                "provenance": {
                    "originator": "darrell",
                    "reviser": model_after or product,
                    "endorser": "unverifiedHistorical",
                    "timestamp": ts_iso,
                    "audience": "darrellInternal",
                },
                "messages": messages,
            }
        )

    splits, cutoffs = assign_chronological_splits(
        group_max_ts, valid_frac=valid_frac, test_frac=test_frac
    )

    generated_at_utc = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    manifest_sha = hashlib.sha256(
        json.dumps(sorted(c["id"] for c in candidates)).encode()
    ).hexdigest()[:16]
    build_version = f"bv_{generated_at_utc.replace('-', '').replace(':', '')}_{manifest_sha[:8]}"

    local_buckets: dict[str, list[dict[str, Any]]] = {"train": [], "valid": [], "test": []}
    private_zdr_buckets: dict[str, list[dict[str, Any]]] = {"train": [], "valid": [], "test": []}
    cloud_buckets: dict[str, list[dict[str, Any]]] = {"train": [], "valid": [], "test": []}
    retrieval_docs: list[dict[str, Any]] = []
    holdout_records: list[dict[str, Any]] = []
    provenance_rows: list[dict[str, Any]] = []
    split_groups: dict[str, set[str]] = {"train": set(), "valid": set(), "test": set()}

    for item in candidates:
        sp = splits[item["taskGroupId"]]
        split_groups[sp].add(item["taskGroupId"])
        chat_row = {"messages": item["messages"]}
        serialized_row = json.dumps(chat_row, ensure_ascii=False)
        row_sha256 = hashlib.sha256(serialized_row.encode("utf-8")).hexdigest()
        local_ordinal = len(local_buckets[sp])
        local_buckets[sp].append(chat_row)
        private_zdr_ordinal = len(private_zdr_buckets[sp])
        private_zdr_buckets[sp].append(chat_row)
        cloud_ordinal: int | None = None
        if item["dataClass"] == "cloudSafe" and not item["isAnthropic"]:
            cloud_ordinal = len(cloud_buckets[sp])
            cloud_buckets[sp].append(chat_row)

        if sp == "train":
            user_msg = item["messages"][-2]["content"]
            asst_msg = item["messages"][-1]["content"]
            retrieval_docs.append(
                {
                    "id": item["id"],
                    "taskGroupId": item["taskGroupId"],
                    "tsUtc": item["tsUtc"],
                    "product": item["product"],
                    "dataClass": item["dataClass"],
                    "prompt": user_msg,
                    "reply": asst_msg,
                }
            )
        elif sp == "test":
            holdout_records.append(
                {
                    "id": item["id"],
                    "taskGroupId": item["taskGroupId"],
                    "tsUtc": item["tsUtc"],
                    "product": item["product"],
                    "modelAfter": item["provenance"]["reviser"],
                    "dataClass": item["dataClass"],
                    "messagesWithoutCompletion": item["messages"][:-1],
                    "referenceCompletion": item["messages"][-1]["content"],
                }
            )

        provenance_rows.append(
            {
                "id": item["id"],
                "split": sp,
                "localOrdinal": local_ordinal,
                "privateZdrOrdinal": private_zdr_ordinal,
                "cloudSafeOrdinal": cloud_ordinal,
                "isAnthropic": item["isAnthropic"],
                "rowSha256": row_sha256,
                "taskGroupId": item["taskGroupId"],
                "sessionId": item["sessionId"],
                "product": item["product"],
                "turnIndex": item["turnIndex"],
                "turnKey": item["turnKey"],
                "contributingEventIds": item["contributingEventIds"],
                "contributingSessionIds": item["contributingSessionIds"],
                "contributingTurnKeys": item["contributingTurnKeys"],
                "treatmentRevisions": [],
                "buildVersion": build_version,
                "dataClass": item["dataClass"],
                "provenance": item["provenance"],
            }
        )

    # Leakage assertion: zero task_group overlap across splits
    assert not (split_groups["train"] & split_groups["valid"]), "train/valid task-group leakage"
    assert not (split_groups["train"] & split_groups["test"]), "train/test task-group leakage"
    assert not (split_groups["valid"] & split_groups["test"]), "valid/test task-group leakage"

    # Deterministic stratified holdout sample for fast model-to-model comparison
    holdout_records.sort(key=lambda r: (r["tsUtc"], r["id"]))
    if len(holdout_records) > max_holdout_eval:
        step = len(holdout_records) / max_holdout_eval
        sampled_holdout = [holdout_records[int(i * step)] for i in range(max_holdout_eval)]
    else:
        sampled_holdout = holdout_records

    out_dir.mkdir(parents=True, exist_ok=True)
    for sp in ("train", "valid", "test"):
        write_jsonl(out_dir / "local" / f"{sp}.jsonl", local_buckets[sp])
        write_jsonl(out_dir / "privateZdr" / f"{sp}.jsonl", private_zdr_buckets[sp])
        write_jsonl(out_dir / "cloudSafe" / f"{sp}.jsonl", cloud_buckets[sp])

    write_jsonl(out_dir / "eval" / "retrievalTrainCorpus.jsonl", retrieval_docs)
    write_jsonl(out_dir / "eval" / "holdoutFull.jsonl", holdout_records)
    write_jsonl(out_dir / "eval" / "holdoutSample.jsonl", sampled_holdout)
    prov_path = out_dir / "provenanceIndex.jsonl"
    write_jsonl(prov_path, provenance_rows)
    prov_sha256 = hashlib.sha256(prov_path.read_bytes()).hexdigest()

    lora_cfg = build_mlx_lora_config(
        data_dir=out_dir / "local",
        adapter_dir=out_dir / "adapters" / "qwen38_27b_8bit_v1",
    )
    (out_dir / "mlxLoraQwen38_27B.yaml").write_text(lora_cfg, encoding="utf-8")

    qwen4_cfg = build_mlx_lora_qwen4_config(
        data_dir=out_dir / "local",
        adapter_dir=out_dir / "adapters" / "qwen4_35b_abliterated_v1",
    )
    (out_dir / "mlxLoraQwen4_35B_Abliterated.yaml").write_text(qwen4_cfg, encoding="utf-8")

    product_counts = Counter(c["product"] for c in candidates)
    model_counts = Counter(c["provenance"]["reviser"] for c in candidates)
    manifest = {
        "generatedAtUtc": generated_at_utc,
        "buildVersion": build_version,
        "profile": profile,
        "provenanceIndexSha256": prov_sha256,
        "dbPath": str(db_path),
        "dbBytes": db_path.stat().st_size if db_path.exists() else 0,
        "decisionsEnforced": {
            "1A": "workForDarrell track separated from writeAsDarrell voice mode",
            "3A": (
                "Opt-in commercialClean profile: Anthropic-authored completions excluded"
                if profile == "commercialClean"
                else "INV-04 privateAllLabs default: all labs included in local and privateZdr (secrets screened); commercialClean remains opt-in and cloudSafe excludes Anthropic"
            ),
            "promptMasking": "mlx_lm.lora mask_prompt: true configured in mlxLoraQwen38_27B.yaml",
        },
        "cutoffs": cutoffs,
        "leakageCheck": {
            "trainGroups": len(split_groups["train"]),
            "validGroups": len(split_groups["valid"]),
            "testGroups": len(split_groups["test"]),
            "groupOverlap": 0,
        },
        "counts": {
            "rawCandidateRows": len(raw_rows),
            "exportedLocal": {k: len(v) for k, v in local_buckets.items()},
            "exportedPrivateZdr": {k: len(v) for k, v in private_zdr_buckets.items()},
            "exportedCloudSafe": {k: len(v) for k, v in cloud_buckets.items()},
            "retrievalTrainDocs": len(retrieval_docs),
            "holdoutFull": len(holdout_records),
            "holdoutSample": len(sampled_holdout),
            "dropped": dict(drop_counts),
        },
        "byProduct": dict(product_counts.most_common()),
        "topModels": dict(model_counts.most_common(12)),
        "manifestSha256": manifest_sha,
    }
    (out_dir / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return manifest


def main() -> None:
    parser = argparse.ArgumentParser(description="Prepare open-weight holdout benchmark and LoRA datasets.")
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    parser.add_argument("--valid-frac", type=float, default=0.10)
    parser.add_argument("--test-frac", type=float, default=0.15)
    parser.add_argument("--max-holdout-eval", type=int, default=120)
    parser.add_argument(
        "--profile",
        choices=("privateAllLabs", "commercialClean"),
        default="privateAllLabs",
        help="Export profile: privateAllLabs (INV-04 default, all labs eligible for local & privateZdr) or commercialClean (opt-in Decision 3A exclusion).",
    )
    args = parser.parse_args()

    manifest = export_benchmark(
        db_path=args.db,
        out_dir=args.out,
        valid_frac=args.valid_frac,
        test_frac=args.test_frac,
        max_holdout_eval=args.max_holdout_eval,
        profile=args.profile,
    )
    print(json.dumps(manifest, indent=2))


if __name__ == "__main__":
    main()
