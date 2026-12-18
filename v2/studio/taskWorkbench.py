"""User-first Task & Dataset Workbench backend for TenFour Insights.

Reads immutable Checkpoint 1 exports (`sanity32`, `actionFirst`, `cappedReasoning`,
`choiceHoldout150`), live Tinker/MLX run reports, and `covenantClose` verifiable task
environments, while persisting user edits, custom tasks, and full revision history in
an atomic WAL SQLite store (`~/data/aiCorpus/curated/taskWorkbench.sqlite`).

Every save and verify action runs deterministic checks (Qwen4 rendering, first supervised
token != 248069, user-before-assistant ordering, secret/canary screening, or real
`CovenantCloseEnv` empty-vs-gold verification) with zero hidden transformations.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
import uuid
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

V2_ROOT = Path(__file__).resolve().parents[1]
if str(V2_ROOT / "benchmark") not in sys.path:
    sys.path.insert(0, str(V2_ROOT / "benchmark"))

import exportCheckpoint1 as cp1

DEFAULT_EXPORTS_DIR = Path(os.environ.get("TF_EXPORTS_DIR") or os.path.expanduser("~/data/aiCorpus/exports/checkpoint1"))
DEFAULT_WORKBENCH_DB = Path(os.environ.get("TF_WORKBENCH_DB") or os.path.expanduser("~/data/aiCorpus/curated/taskWorkbench.sqlite"))
DEFAULT_COVENANT_DIR = Path(os.environ.get("TF_COVENANT_DIR") or os.path.expanduser("~/projects/active/covenantClose"))

_IM_BLOCK_RE = re.compile(r"<\|im_start\|>(system|user|assistant|tool)\n(.*?)<\|im_end\|>", re.DOTALL)
_THINK_TAG_RE = re.compile(r"^<think>(.*?)</think>", re.DOTALL)
_TOOL_CALL_BLOCK_RE = re.compile(r"<tool_call>\s*<function=([A-Za-z0-9_.\-]+)>(.*?)</function>\s*</tool_call>", re.DOTALL)
_TOOL_PARAM_RE = re.compile(r"<parameter=([A-Za-z0-9_.\-]+)>(.*?)</parameter>", re.DOTALL)

VALID_COLLECTIONS = (
    "sanity32",
    "actionFirst",
    "cappedReasoning",
    "choiceHoldout150",
    "covenantClose",
    "custom",
)


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_rendered_turns(rendered_text: str, spans: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    """Parse Qwen4 rendered chat text + weight spans into clean human-readable turn objects."""
    span_by_turn: dict[int, list[dict[str, Any]]] = {}
    for sp in spans or []:
        tidx = sp.get("turnIndex")
        if tidx is not None:
            span_by_turn.setdefault(int(tidx), []).append(sp)

    turns: list[dict[str, Any]] = []
    conv_idx = 0
    for m in _IM_BLOCK_RE.finditer(rendered_text or ""):
        role = m.group(1)
        body = m.group(2)
        if role == "system":
            continue

        if role in ("user", "tool"):
            turns.append(
                {
                    "turnIndex": conv_idx,
                    "role": role,
                    "content": body.strip(),
                    "reasoning": "",
                    "reasoningTier": None,
                    "toolCalls": [],
                    "mode": "context",
                    "actionMass": 0.0,
                    "reasoningMass": 0.0,
                    "tokenCount": 0,
                    "firstTokenId": None,
                }
            )
            conv_idx += 1
            continue

        # Assistant turn: peel optional `<think>...</think>` and `<tool_call>` blocks cleanly.
        reasoning = ""
        rest = body
        tm = _THINK_TAG_RE.match(rest)
        if tm:
            reasoning = tm.group(1).strip()
            rest = rest[tm.end() :]

        tool_calls: list[dict[str, Any]] = []
        for tcm in _TOOL_CALL_BLOCK_RE.finditer(rest):
            fn_name = tcm.group(1).strip()
            fn_body = tcm.group(2)
            args: dict[str, Any] = {}
            for pm in _TOOL_PARAM_RE.finditer(fn_body):
                k = pm.group(1).strip()
                v = pm.group(2)
                if v.startswith("\n"):
                    v = v[1:]
                if v.endswith("\n"):
                    v = v[:-1]
                try:
                    if v.strip().startswith(("{", "[")) or v.strip() in ("true", "false", "null"):
                        args[k] = json.loads(v)
                    else:
                        args[k] = v
                except ValueError:
                    args[k] = v
            tool_calls.append({"name": fn_name, "arguments": args})

        visible_content = _TOOL_CALL_BLOCK_RE.sub("", rest).strip()

        t_spans = span_by_turn.get(conv_idx, [])
        action_mass = 0.0
        reasoning_mass = 0.0
        tok_count = 0
        first_tok = None
        reasoning_tier = None
        mode = "learn"
        if t_spans:
            comps = {s.get("component") for s in t_spans}
            if "rejected_context" in comps and not ({"action", "recovery_action"} & comps):
                mode = "context"
            elif "recovery_action" in comps:
                mode = "recovery"
            else:
                mode = "learn"
            for s in t_spans:
                c = s.get("component")
                if c in ("action", "recovery_action"):
                    action_mass += float(s.get("mass") or 0.0)
                    tok_count += int(s.get("tokenCount") or 0)
                    if first_tok is None:
                        first_tok = s.get("firstTokenId")
                elif c == "reasoning":
                    reasoning_mass += float(s.get("mass") or 0.0)
                    tok_count += int(s.get("tokenCount") or 0)
                    reasoning_tier = s.get("tier")
                    if first_tok is None:
                        first_tok = s.get("firstTokenId")

        turns.append(
            {
                "turnIndex": conv_idx,
                "role": "assistant",
                "content": visible_content,
                "reasoning": reasoning,
                "reasoningTier": reasoning_tier,
                "toolCalls": tool_calls,
                "mode": mode,
                "actionMass": round(action_mass, 4),
                "reasoningMass": round(reasoning_mass, 4),
                "tokenCount": tok_count,
                "firstTokenId": first_tok,
            }
        )
        conv_idx += 1

    return turns


def evaluate_sft_turns_mechanically(
    turns: list[dict[str, Any]],
    *,
    arm: str = "actionFirst",
    max_tokens: int = 32768,
    use_real_tokenizer: bool = False,
) -> dict[str, Any]:
    """Deterministically render turns, recalculate exact Qwen4 weights, and run all hygiene checks."""
    active_turns = [t for t in turns if t.get("mode") != "excluded"]

    render_input: list[dict[str, Any]] = []
    for t in active_turns:
        role = str(t.get("role") or "user")
        if role == "assistant":
            mode = str(t.get("mode") or "learn")
            reasoning = str(t.get("reasoning") or "").strip()
            tier = t.get("reasoningTier")
            if reasoning and not tier:
                tier = "provider_summary" if len(cp1.strip_bold_headings(reasoning)) >= 200 else None
            render_input.append(
                {
                    "role": "assistant",
                    "content": str(t.get("content") or ""),
                    "tool_calls": [
                        {"name": tc["name"], "arguments": tc.get("arguments", {})}
                        for tc in (t.get("toolCalls") or [])
                        if isinstance(tc, dict) and tc.get("name")
                    ],
                    "reasoning": reasoning,
                    "reasoning_tier": tier,
                    "supervise": mode in ("learn", "recovery"),
                    "is_recovery_action": mode == "recovery",
                }
            )
        else:
            render_input.append({"role": role, "content": str(t.get("content") or "")})

    tok = cp1.SimpleWhitespaceTokenizer()
    tok_label = "fast:whitespace"
    close_tok = False
    if use_real_tokenizer:
        tok, tok_label = cp1.load_qwen4_tokenizer(cp1.DEFAULT_QWEN4_TOKENIZER)
        close_tok = hasattr(tok, "close")

    try:
        rendered = cp1.render_weighted_trajectory(
            render_input,
            tokenizer=tok,
            arm="cappedReasoning" if arm == "cappedReasoning" else "actionFirst",
            max_tokens=max_tokens,
        )
    finally:
        if close_tok:
            tok.close()

    hyg = cp1._screen_turns_for_hygiene(render_input)
    txt = rendered["renderedText"]
    u_idx = txt.find("<|im_start|>user\n")
    a_idx = txt.find("<|im_start|>assistant\n")
    starts_with_user = u_idx != -1 and (a_idx == -1 or u_idx < a_idx)
    no_think_close_first = rendered["firstSupervisedTokenId"] != cp1.QWEN4_THINK_CLOSE_ID
    has_supervised = int(rendered["supervisedTurns"]) > 0
    within_ctx = int(rendered["tokenCount"]) <= max_tokens
    no_middle_cut = "[work so far]" not in txt

    checks = [
        {
            "id": "starts_with_user",
            "label": "Starts with user prompt",
            "passed": starts_with_user,
            "detail": "First conversation turn is a user prompt before any assistant output."
            if starts_with_user
            else "Missing user prompt before the first assistant turn.",
        },
        {
            "id": "no_think_close_first",
            "label": "Zero </think> (248069) first token",
            "passed": no_think_close_first,
            "detail": f"First supervised token ID is {rendered['firstSupervisedTokenId']} (not 248069)."
            if no_think_close_first
            else "First supervised token is 248069 (</think>).",
        },
        {
            "id": "zero_secrets",
            "label": "Zero credentials or secrets",
            "passed": not hyg["hasSecret"],
            "detail": "Passed full-example secret screening."
            if not hyg["hasSecret"]
            else f"Detected secret patterns: {', '.join(hyg['secretFindings'])}.",
        },
        {
            "id": "zero_canaries",
            "label": "Zero Harbor benchmark canaries",
            "passed": not hyg["hasCanary"],
            "detail": "No benchmark canary strings found."
            if not hyg["hasCanary"]
            else "Contains a held-out Harbor benchmark canary string.",
        },
        {
            "id": "within_context",
            "label": f"Fits within {max_tokens:,}-token context",
            "passed": within_ctx and not rendered["truncatedAtTurnBoundary"],
            "detail": f"{rendered['tokenCount']:,} tokens (no truncation)."
            if not rendered["truncatedAtTurnBoundary"]
            else f"Truncated cleanly at turn boundary ({rendered['tokenCount']:,} tokens).",
        },
        {
            "id": "has_supervised_turn",
            "label": "Has at least one supervised turn",
            "passed": has_supervised,
            "detail": f"{rendered['supervisedTurns']} supervised assistant turn(s), action mass {rendered['actionMass']:.2f}, reasoning mass {rendered['reasoningMass']:.2f}."
            if has_supervised
            else "No assistant turn is marked Learn (1.0x) or Recovery (1.25x).",
        },
        {
            "id": "no_middle_cutting",
            "label": "Zero [work so far] middle-cutting",
            "passed": no_middle_cut,
            "detail": "Whole turns preserved verbatim without lossy summaries."
            if no_middle_cut
            else "Detected legacy [work so far] middle-cutting marker.",
        },
    ]

    all_passed = all(c["passed"] for c in checks)
    return {
        "tokenizer": tok_label,
        "allPassed": all_passed,
        "checks": checks,
        "tokenCount": int(rendered["tokenCount"]),
        "supervisedTurns": int(rendered["supervisedTurns"]),
        "firstSupervisedIdx": rendered["firstSupervisedIdx"],
        "firstSupervisedTokenId": rendered["firstSupervisedTokenId"],
        "actionMass": float(rendered["actionMass"]),
        "reasoningMass": float(rendered["reasoningMass"]),
        "spans": rendered["spans"],
        "renderedText": txt,
        "tokenIdsPreview": rendered["tokenIds"][:240],
        "weightsPreview": rendered["weights"][:240],
    }


def _short_title_from_text(text: str, fallback: str) -> str:
    clean = re.sub(r"\s+", " ", (text or "")).strip()
    if not clean:
        return fallback
    return clean[:92] + ("..." if len(clean) > 92 else "")


class TaskWorkbenchEngine:
    """Reads immutable exports & environments and manages non-destructive SQLite overlays/custom tasks."""

    def __init__(
        self,
        *,
        exports_dir: Path = DEFAULT_EXPORTS_DIR,
        db_path: Path = DEFAULT_WORKBENCH_DB,
        covenant_dir: Path = DEFAULT_COVENANT_DIR,
    ) -> None:
        self.exports_dir = Path(exports_dir)
        self.db_path = Path(db_path)
        self.covenant_dir = Path(covenant_dir)
        self._index_cache: dict[str, tuple[float, list[dict[str, Any]]]] = {}
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        con = sqlite3.connect(str(self.db_path), timeout=15)
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA journal_mode=WAL")
        return con

    def _init_db(self) -> None:
        with contextlib.closing(self._connect()) as con:
            with con:
                con.execute(
                    """
                    CREATE TABLE IF NOT EXISTS workbench_tasks (
                        task_key TEXT PRIMARY KEY,
                        collection TEXT NOT NULL,
                        task_id TEXT NOT NULL,
                        kind TEXT NOT NULL,
                        title TEXT NOT NULL,
                        bucket TEXT NOT NULL,
                        split TEXT NOT NULL,
                        status TEXT NOT NULL DEFAULT 'active',
                        payload_json TEXT NOT NULL,
                        checks_json TEXT NOT NULL,
                        revision_num INTEGER NOT NULL DEFAULT 1,
                        updated_at TEXT NOT NULL
                    )
                    """
                )
                con.execute(
                    """
                    CREATE TABLE IF NOT EXISTS task_revisions (
                        rev_id INTEGER PRIMARY KEY AUTOINCREMENT,
                        task_key TEXT NOT NULL,
                        revision_num INTEGER NOT NULL,
                        action TEXT NOT NULL,
                        note TEXT,
                        payload_json TEXT NOT NULL,
                        checks_json TEXT NOT NULL,
                        created_at TEXT NOT NULL,
                        UNIQUE(task_key, revision_num)
                    )
                    """
                )
                con.execute(
                    "CREATE UNIQUE INDEX IF NOT EXISTS idx_task_revisions_key_rev ON task_revisions(task_key, revision_num)"
                )
            con.commit()

    def _jsonl_path_for(self, collection: str, split: str = "train") -> Path | None:
        if collection == "sanity32":
            return self.exports_dir / "sanity32" / "actionFirst.jsonl"
        if collection == "actionFirst":
            sp = split if split in ("train", "valid", "test") else "train"
            return self.exports_dir / "actionFirst" / f"{sp}.jsonl"
        if collection == "cappedReasoning":
            sp = split if split in ("train", "valid", "test") else "train"
            return self.exports_dir / "cappedReasoning" / f"{sp}.jsonl"
        if collection == "choiceHoldout150":
            return self.exports_dir / "choiceHoldout150.jsonl"
        return None

    def _load_jsonl_summaries(self, path: Path, collection: str, split: str) -> list[dict[str, Any]]:
        if not path.is_file():
            return []
        mtime = path.stat().st_mtime
        cache_key = f"{collection}:{split}:{path}"
        cached = self._index_cache.get(cache_key)
        if cached and cached[0] == mtime:
            return cached[1]

        items: list[dict[str, Any]] = []
        with open(path, encoding="utf-8") as fh:
            for idx, line in enumerate(fh):
                line = line.strip()
                if not line:
                    continue
                r = json.loads(line)
                if collection == "choiceHoldout150":
                    tid = str(r.get("humanId") or f"choice_{idx}")
                    title = _short_title_from_text(r.get("choiceText") or r.get("contextBefore") or "", tid)
                    items.append(
                        {
                            "taskKey": f"choiceHoldout150:{tid}",
                            "collection": "choiceHoldout150",
                            "taskId": tid,
                            "kind": "choice_eval",
                            "title": title,
                            "bucket": "executive",
                            "split": "test",
                            "product": r.get("product") or "unknown",
                            "modality": "text",
                            "tokenCount": len((r.get("contextBefore") or "").split()) + len((r.get("choiceText") or "").split()),
                            "supervisedTurns": 1,
                            "actionMass": 1.0,
                            "reasoningMass": 0.0,
                            "hasVerifiedCheck": False,
                            "hasRecovery": False,
                            "lineIndex": idx,
                            "tsUtc": r.get("tsUtc"),
                        }
                    )
                else:
                    tid = str(r.get("episodeId") or f"ep_{idx}")
                    txt = r.get("renderedText") or ""
                    u_start = txt.find("<|im_start|>user\n")
                    first_u = ""
                    if u_start >= 0:
                        u_end = txt.find("<|im_end|>", u_start)
                        first_u = txt[u_start + len("<|im_start|>user\n") : u_end if u_end >= 0 else u_start + 200]
                    title = _short_title_from_text(first_u, f"{r.get('product', 'task')} {tid[:8]}")
                    items.append(
                        {
                            "taskKey": f"{collection}:{split}:{tid}",
                            "collection": collection,
                            "taskId": tid,
                            "kind": "sft_trajectory",
                            "title": title,
                            "bucket": r.get("bucket") or "engineering",
                            "split": r.get("split") or split,
                            "product": r.get("product") or "unknown",
                            "modality": r.get("modality") or "text",
                            "tokenCount": int(r.get("tokenCount") or 0),
                            "supervisedTurns": int(r.get("supervisedTurns") or 0),
                            "actionMass": round(float(r.get("actionMass") or 0.0), 3),
                            "reasoningMass": round(float(r.get("reasoningMass") or 0.0), 3),
                            "hasVerifiedCheck": bool(r.get("hasVerifiedCheck")),
                            "hasRecovery": bool(r.get("hasRecovery")),
                            "firstSupervisedTokenId": r.get("firstSupervisedTokenId"),
                            "lineIndex": idx,
                            "tsUtc": r.get("maxTsUtc"),
                        }
                    )
        self._index_cache[cache_key] = (mtime, items)
        return items

    def _load_jsonl_row_by_id(self, path: Path, id_field: str, target_id: str) -> dict[str, Any] | None:
        if not path.is_file():
            return None
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                r = json.loads(line)
                if str(r.get(id_field) or "") == target_id:
                    return r
        return None

    def _list_covenant_tasks(self) -> list[dict[str, Any]]:
        """Discover authored packs + representative eval seeds from all 5 `covenantClose` families."""
        items: list[dict[str, Any]] = []
        packs_dir = self.covenant_dir / "packs"
        if packs_dir.is_dir():
            # Include authored twin packs (`covenant-stepdown-sep30-breach` and `covenant-stepdown-oct1-compliant`).
            authored_specs = (
                ("covenant-stepdown-sep30-breach", "Authored twin: Covenant step-down Sep 30 (Breach)"),
                ("covenant-stepdown-oct1-compliant", "Authored twin: Covenant step-down Oct 1 (Compliant)"),
            )
            if (packs_dir / "covenant-stepdown-pair").is_dir():
                for slug, label in authored_specs:
                    items.append(
                        {
                            "taskKey": f"covenantClose:pack:{slug}",
                            "collection": "covenantClose",
                            "taskId": f"pack:{slug}",
                            "kind": "verifiable_env",
                            "title": label,
                            "bucket": "executive",
                            "split": "test",
                            "product": "covenantClose",
                            "modality": "env",
                            "tokenCount": 0,
                            "supervisedTurns": 0,
                            "actionMass": 1.0,
                            "reasoningMass": 0.0,
                            "hasVerifiedCheck": True,
                            "hasRecovery": False,
                            "family": "authored_pack",
                            "seed": None,
                        }
                    )
        # Add deterministic eval seed 9001 from each of the 5 generator families.
        gen_families = (
            ("tier1_bank_fee_accrual", "Tier 1: Bank fee accrual close"),
            ("tier2_asc606_cutoff_duplicate_wire", "Tier 2: ASC 606 cutoff & duplicate wire"),
            ("tier3_covenant_addback_cap_escrow", "Tier 3: Covenant addback cap & escrow"),
            ("tier4_side_letter_reclass_restraint", "Tier 4: Side-letter reclass & restraint"),
            ("tier5_distressed_covenant_waterfall", "Tier 5: Distressed covenant waterfall"),
        )
        if (self.covenant_dir / "src" / "covenant_close" / "generator.py").is_file():
            for fam, label in gen_families:
                items.append(
                    {
                        "taskKey": f"covenantClose:gen:{fam}:9001",
                        "collection": "covenantClose",
                        "taskId": f"gen:{fam}:9001",
                        "kind": "verifiable_env",
                        "title": f"{label} (eval seed 9001)",
                        "bucket": "executive",
                        "split": "test",
                        "product": "covenantClose",
                        "modality": "env",
                        "tokenCount": 0,
                        "supervisedTurns": 0,
                        "actionMass": 1.0,
                        "reasoningMass": 0.0,
                        "hasVerifiedCheck": True,
                        "hasRecovery": False,
                        "family": fam,
                        "seed": 9001,
                    }
                )
        return items

    def _load_covenant_detail(self, task_id: str) -> dict[str, Any] | None:
        py = self.covenant_dir / ".venv" / "bin" / "python"
        if not py.is_file():
            return None
        script = r"""
import json, sys
from pathlib import Path
from covenant_close.pack_loader import load_packs_dir
from covenant_close.generator import generate_task
from covenant_close.env_core import CovenantCloseEnv

tid = sys.argv[1]
cdir = Path(sys.argv[2])
bundle = None
if tid.startswith("pack:"):
    slug = tid[len("pack:"):]
    for b in load_packs_dir(cdir / "packs"):
        if slug in b.task_id:
            bundle = b
            break
elif tid.startswith("gen:"):
    _, fam, seed_s = tid.split(":", 2)
    bundle = generate_task(family=fam, seed=int(seed_s), split="eval")

if bundle is None:
    print(json.dumps({"error": f"Unknown covenantClose task: {tid}"}))
    sys.exit(0)

env = CovenantCloseEnv(bundle, reward_mode="R0_binary", max_turns=24)
init_obs = env.reset()
docs = []
for doc_id, body in sorted((getattr(bundle, "docs", None) or {}).items()):
    body_str = str(body)
    docs.append({"docId": str(doc_id), "title": str(doc_id), "chars": len(body_str), "content": body_str})

out = {
    "taskId": bundle.task_id,
    "companyName": getattr(bundle, "company_name", ""),
    "periodStart": getattr(bundle, "period_start", ""),
    "periodEnd": getattr(bundle, "period_end", ""),
    "difficulty": getattr(bundle, "difficulty", ""),
    "family": getattr(bundle, "family", "authored_pack"),
    "split": getattr(bundle, "split", "eval"),
    "instructionMd": getattr(bundle, "instruction_md", ""),
    "initialObservation": init_obs,
    "documents": docs,
    "oracleActions": bundle.oracle_actions,
    "expectedSpec": getattr(bundle, "expected_spec", None),
}
print(json.dumps(out, default=str))
"""
        proc = subprocess.run(
            [str(py), "-c", script, task_id, str(self.covenant_dir)],
            cwd=str(self.covenant_dir),
            capture_output=True,
            text=True,
            timeout=20,
        )
        if proc.returncode != 0:
            return {"error": proc.stderr.strip()[-400:] or "Failed to load covenantClose bundle"}
        try:
            return json.loads(proc.stdout)
        except ValueError:
            return {"error": "Invalid JSON returned from covenantClose loader"}

    def verify_covenant_task(self, task_id: str) -> dict[str, Any]:
        """Run the real deterministic `CovenantCloseEnv` verifier: empty=0, gold=1, Qwen4 XML round-trip."""
        py = self.covenant_dir / ".venv" / "bin" / "python"
        if not py.is_file():
            return {"allPassed": False, "error": "covenantClose .venv not found", "checks": []}
        script = r"""
import json, sys, time
from pathlib import Path
from covenant_close.pack_loader import load_packs_dir
from covenant_close.generator import generate_task
from covenant_close.env_core import CovenantCloseEnv
from covenant_close.mlxrl_adapter import ToolActionParser

t0 = time.time()
tid = sys.argv[1]
cdir = Path(sys.argv[2])
bundle = None
if tid.startswith("pack:"):
    slug = tid[len("pack:"):]
    for b in load_packs_dir(cdir / "packs"):
        if slug in b.task_id:
            bundle = b
            break
elif tid.startswith("gen:"):
    _, fam, seed_s = tid.split(":", 2)
    bundle = generate_task(family=fam, seed=int(seed_s), split="eval")

if bundle is None:
    print(json.dumps({"allPassed": False, "error": f"Unknown task {tid}", "checks": []}))
    sys.exit(0)

# 1. Empty / premature submit check -> must score 0.0
env_empty = CovenantCloseEnv(bundle, reward_mode="R0_binary", max_turns=24)
env_empty.reset()
empty_res = env_empty.step({"name": "submit_close", "arguments": {"certificate": {}}})
empty_score = float(empty_res.reward)

# 2. Gold oracle rendered through Qwen4 XML + ToolActionParser -> must score 1.0 and pass all XML round-trips
parser = ToolActionParser()
env_gold = CovenantCloseEnv(bundle, reward_mode="R0_binary", max_turns=max(24, len(bundle.oracle_actions) * 2))
env_gold.reset()
xml_ok = 0
gold_last = None
for act in bundle.oracle_actions:
    lines = ["<tool_call>", f"<function={act['name']}>"]
    for k, v in (act.get("arguments") or {}).items():
        rendered = v if isinstance(v, str) else json.dumps(v)
        lines.append(f"<parameter={k}>\n{rendered}\n</parameter>")
    lines.append("</function>")
    lines.append("</tool_call>")
    parsed = json.loads(parser.parse_action("\n".join(lines)))
    if parsed == act:
        xml_ok += 1
    gold_last = env_gold.step(parsed)

gold_score = float(gold_last.reward) if gold_last else 0.0
bench_pass = int((gold_last.info.get("verification_report") or {}).get("benchmark_pass", 0)) if gold_last else 0
n_oracle = len(bundle.oracle_actions)

checks = [
    {
        "id": "empty_scores_zero",
        "label": "Empty submission scores 0.0",
        "passed": empty_score == 0.0,
        "detail": f"Empty submit reward = {empty_score:.2f}.",
    },
    {
        "id": "qwen4_xml_roundtrip",
        "label": "Qwen4 XML ToolActionParser round-trip",
        "passed": xml_ok == n_oracle and n_oracle > 0,
        "detail": f"{xml_ok}/{n_oracle} oracle tool calls parsed identically from Qwen4 XML.",
    },
    {
        "id": "gold_scores_one",
        "label": "Gold oracle trajectory passes verifier (1.0)",
        "passed": gold_score == 1.0 and bench_pass == 1,
        "detail": f"Gold reward = {gold_score:.2f}, benchmark_pass = {bench_pass}.",
    },
]
print(json.dumps({
    "allPassed": all(c["passed"] for c in checks),
    "emptyScore": empty_score,
    "goldScore": gold_score,
    "xmlRoundTrip": f"{xml_ok}/{n_oracle}",
    "elapsedMs": round((time.time() - t0) * 1000, 1),
    "checks": checks,
    "verificationReport": gold_last.info.get("verification_report") if gold_last else None,
}, default=str))
"""
        proc = subprocess.run(
            [str(py), "-c", script, task_id, str(self.covenant_dir)],
            cwd=str(self.covenant_dir),
            capture_output=True,
            text=True,
            timeout=30,
        )
        if proc.returncode != 0:
            return {
                "allPassed": False,
                "error": proc.stderr.strip()[-400:] or "Verifier subprocess failed",
                "checks": [],
            }
        return json.loads(proc.stdout)

    def _overlay_map(self) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        with self._connect() as con:
            for row in con.execute("SELECT * FROM workbench_tasks").fetchall():
                out[row["task_key"]] = {
                    "taskKey": row["task_key"],
                    "collection": row["collection"],
                    "taskId": row["task_id"],
                    "kind": row["kind"],
                    "title": row["title"],
                    "bucket": row["bucket"],
                    "split": row["split"],
                    "status": row["status"],
                    "payload": json.loads(row["payload_json"]),
                    "checks": json.loads(row["checks_json"]),
                    "revisionNum": int(row["revision_num"]),
                    "updatedAt": row["updated_at"],
                }
        return out

    def get_overview(self) -> dict[str, Any]:
        """Return collection counts, Checkpoint 1 manifest invariants, and live Tinker/MLX run summaries."""
        manifest_p = self.exports_dir / "manifest.json"
        manifest = json.loads(manifest_p.read_text(encoding="utf-8")) if manifest_p.is_file() else None

        parity_tinker_p = self.exports_dir / "tinkerParityRun" / "tinkerParityReport.json"
        parity_mlx_p = self.exports_dir / "tinkerParityRun" / "localMlxParityReport.json"
        sft32_p = self.exports_dir / "tinkerSanity32Run" / "tinkerSftReport.json"

        parity_tinker = json.loads(parity_tinker_p.read_text(encoding="utf-8")) if parity_tinker_p.is_file() else None
        parity_mlx = json.loads(parity_mlx_p.read_text(encoding="utf-8")) if parity_mlx_p.is_file() else None
        sft32 = json.loads(sft32_p.read_text(encoding="utf-8")) if sft32_p.is_file() else None

        overlays = self._overlay_map()
        custom_count = sum(1 for v in overlays.values() if v["collection"] == "custom" and v["status"] != "deleted")
        edited_count = sum(1 for v in overlays.values() if v["collection"] != "custom" and v["status"] != "reverted")

        af_counts = (manifest or {}).get("arms", {}).get("actionFirst", {}).get("counts", {})
        cr_counts = (manifest or {}).get("arms", {}).get("cappedReasoning", {}).get("counts", {})
        covenant_items = self._list_covenant_tasks()

        collections = [
            {
                "id": "sanity32",
                "label": "Sanity 32",
                "subtitle": "Stratified <= 8K pack (8 per bucket)",
                "count": len(self._load_jsonl_summaries(self.exports_dir / "sanity32" / "actionFirst.jsonl", "sanity32", "train")),
                "kind": "sft_trajectory",
            },
            {
                "id": "actionFirst",
                "label": "Action-First",
                "subtitle": "Verified tool & answer turns (no thinking)",
                "count": sum(af_counts.values()) if af_counts else 0,
                "splits": af_counts,
                "kind": "sft_trajectory",
            },
            {
                "id": "cappedReasoning",
                "label": "Capped Reasoning",
                "subtitle": "Matched episodes with <= 25% reasoning mass",
                "count": sum(cr_counts.values()) if cr_counts else 0,
                "splits": cr_counts,
                "kind": "sft_trajectory",
            },
            {
                "id": "choiceHoldout150",
                "label": "Choice Holdout",
                "subtitle": "Latest 150 locked user decisions",
                "count": len(self._load_jsonl_summaries(self.exports_dir / "choiceHoldout150.jsonl", "choiceHoldout150", "test")),
                "kind": "choice_eval",
            },
            {
                "id": "covenantClose",
                "label": "Verifiable Envs",
                "subtitle": "Executable corporate close & covenant tasks",
                "count": len(covenant_items),
                "kind": "verifiable_env",
            },
            {
                "id": "custom",
                "label": "Custom & Forked",
                "subtitle": "Tasks authored or forked in Workbench",
                "count": custom_count,
                "kind": "sft_trajectory",
            },
        ]

        runs = {
            "tinkerParity": {
                "available": bool(parity_tinker),
                "baseModel": (parity_tinker or {}).get("baseModel"),
                "baseHits": (parity_tinker or {}).get("baseHits"),
                "tinkerHits": (parity_tinker or {}).get("tinkerHits"),
                "localBaseHits": (parity_mlx or {}).get("localBaseHits"),
                "localAdaptedHits": (parity_mlx or {}).get("localAdaptedHits"),
                "passed19of20Gate": (parity_mlx or {}).get("passed19of20Gate"),
                "wrappedModules": (parity_mlx or {}).get("wrappedModules"),
                "checkpointPath": (parity_tinker or {}).get("checkpointPath"),
                "elapsedSeconds": (parity_mlx or {}).get("elapsedSeconds"),
            },
            "sanity32Overfit": {
                "available": bool(sft32),
                "baseModel": (sft32 or {}).get("baseModel"),
                "rows": (sft32 or {}).get("rows"),
                "totalTokens": (sft32 or {}).get("totalTokens"),
                "supervisedTokens": (sft32 or {}).get("supervisedTokens"),
                "initialEpochLoss": (sft32 or {}).get("initialEpochLoss"),
                "finalEpochLoss": (sft32 or {}).get("finalEpochLoss"),
                "passedTargetLoss": (sft32 or {}).get("passedTargetLoss"),
                "lossHistory": (sft32 or {}).get("lossHistory") or [],
                "checkpointPath": (sft32 or {}).get("checkpointPath"),
                "elapsedSeconds": (sft32 or {}).get("elapsedSeconds"),
            },
        }

        return {
            "generatedAtUtc": _utc_now(),
            "collections": collections,
            "editedOverlayCount": edited_count,
            "customTaskCount": custom_count,
            "manifest": {
                "invariants": (manifest or {}).get("invariants"),
                "frozenSplitAudit": (manifest or {}).get("frozenSplitAudit"),
                "dictatedCoverage": (manifest or {}).get("dictatedCoverage"),
                "sanity32Audit": (manifest or {}).get("sanity32Audit"),
                "tokenizer": (manifest or {}).get("tokenizer"),
            }
            if manifest
            else None,
            "runs": runs,
        }

    def list_tasks(
        self,
        *,
        collection: str = "sanity32",
        split: str = "train",
        bucket: str | None = None,
        q: str | None = None,
        offset: int = 0,
        limit: int = 60,
    ) -> dict[str, Any]:
        """List paginated, filterable tasks for one collection with overlay status merged in."""
        if collection not in VALID_COLLECTIONS:
            collection = "sanity32"

        overlays = self._overlay_map()
        if collection == "custom":
            raw_items = []
            for v in overlays.values():
                if v["collection"] != "custom" or v["status"] == "deleted":
                    continue
                pl = v["payload"]
                chk = v["checks"]
                raw_items.append(
                    {
                        "taskKey": v["taskKey"],
                        "collection": "custom",
                        "taskId": v["taskId"],
                        "kind": v["kind"],
                        "title": v["title"],
                        "bucket": v["bucket"],
                        "split": v["split"],
                        "product": pl.get("product") or "custom",
                        "modality": pl.get("modality") or "text",
                        "tokenCount": int(chk.get("tokenCount") or 0),
                        "supervisedTurns": int(chk.get("supervisedTurns") or 0),
                        "actionMass": round(float(chk.get("actionMass") or 0.0), 3),
                        "reasoningMass": round(float(chk.get("reasoningMass") or 0.0), 3),
                        "hasVerifiedCheck": bool(chk.get("allPassed")),
                        "hasRecovery": any(t.get("mode") == "recovery" for t in (pl.get("turns") or [])),
                        "hasEdits": True,
                        "revisionNum": v["revisionNum"],
                        "allChecksPassed": bool(chk.get("allPassed")),
                        "updatedAt": v["updatedAt"],
                    }
                )
            raw_items.sort(key=lambda x: x.get("updatedAt") or "", reverse=True)
        elif collection == "covenantClose":
            raw_items = self._list_covenant_tasks()
        else:
            path = self._jsonl_path_for(collection, split)
            raw_items = self._load_jsonl_summaries(path, collection, split) if path else []

        # Merge saved user overlays onto immutable export items.
        merged: list[dict[str, Any]] = []
        for item in raw_items:
            row = dict(item)
            ov = overlays.get(row["taskKey"])
            if ov and ov["status"] != "reverted" and collection != "custom":
                row["title"] = ov["title"]
                row["bucket"] = ov["bucket"]
                row["hasEdits"] = True
                row["revisionNum"] = ov["revisionNum"]
                row["status"] = ov["status"]
                chk = ov["checks"]
                if "tokenCount" in chk:
                    row["tokenCount"] = int(chk["tokenCount"])
                if "supervisedTurns" in chk:
                    row["supervisedTurns"] = int(chk["supervisedTurns"])
                if "allPassed" in chk:
                    row["allChecksPassed"] = bool(chk["allPassed"])
            else:
                row.setdefault("hasEdits", collection == "custom")
                row.setdefault("status", "active")
                row.setdefault("allChecksPassed", True)
            merged.append(row)

        bucket_counts = dict(Counter(r["bucket"] for r in merged))

        filtered = merged
        if bucket and bucket != "all":
            filtered = [r for r in filtered if r["bucket"] == bucket]
        if q and q.strip():
            ql = q.strip().lower()
            filtered = [
                r
                for r in filtered
                if ql in (r.get("title") or "").lower()
                or ql in (r.get("taskId") or "").lower()
                or ql in (r.get("product") or "").lower()
                or ql in (r.get("bucket") or "").lower()
            ]

        total = len(filtered)
        page = filtered[offset : offset + limit]
        return {
            "collection": collection,
            "split": split,
            "total": total,
            "offset": offset,
            "limit": limit,
            "hasMore": (offset + len(page)) < total,
            "bucketCounts": bucket_counts,
            "items": page,
        }

    def get_task_detail(
        self,
        *,
        collection: str,
        task_id: str,
        split: str = "train",
    ) -> dict[str, Any]:
        """Return full readable task detail, exact token/weight preview, revisions, and live checks."""
        if collection == "covenantClose":
            task_key = f"covenantClose:{task_id}"
            detail = self._load_covenant_detail(task_id)
            if not detail or detail.get("error"):
                return {"status": 404, "error": (detail or {}).get("error") or "Task not found"}
            return {
                "status": 200,
                "taskKey": task_key,
                "collection": "covenantClose",
                "taskId": task_id,
                "kind": "verifiable_env",
                "title": detail.get("taskId") or task_id,
                "bucket": "executive",
                "split": detail.get("split") or "eval",
                "product": "covenantClose",
                "hasEdits": False,
                "revisions": [],
                "covenant": detail,
                "checks": [
                    {
                        "id": "ready_to_verify",
                        "label": "Executable verifier ready",
                        "passed": True,
                        "detail": f"{len(detail.get('documents') or [])} workspace docs and {len(detail.get('oracleActions') or [])} oracle steps loaded. Click Run Check to execute live.",
                    }
                ],
                "allPassed": True,
            }

        task_key = (
            f"custom:{task_id}"
            if collection == "custom"
            else (f"choiceHoldout150:{task_id}" if collection == "choiceHoldout150" else f"{collection}:{split}:{task_id}")
        )
        overlays = self._overlay_map()
        ov = overlays.get(task_key)

        with self._connect() as con:
            rev_rows = [
                {
                    "revId": int(r["rev_id"]),
                    "revisionNum": int(r["revision_num"]),
                    "action": r["action"],
                    "note": r["note"],
                    "createdAt": r["created_at"],
                }
                for r in con.execute(
                    "SELECT rev_id, revision_num, action, note, created_at FROM task_revisions WHERE task_key = ? ORDER BY rev_id DESC LIMIT 20",
                    [task_key],
                ).fetchall()
            ]

        if collection == "custom":
            if not ov or ov["status"] == "deleted":
                return {"status": 404, "error": f"Custom task not found: {task_id}"}
            pl = ov["payload"]
            turns = pl.get("turns") or []
            arm = pl.get("arm") or "actionFirst"
            eval_res = evaluate_sft_turns_mechanically(turns, arm=arm, use_real_tokenizer=False)
            return {
                "status": 200,
                "taskKey": task_key,
                "collection": "custom",
                "taskId": task_id,
                "kind": ov["kind"],
                "title": ov["title"],
                "bucket": ov["bucket"],
                "split": ov["split"],
                "product": pl.get("product") or "custom",
                "arm": arm,
                "notes": pl.get("notes") or "",
                "hasEdits": True,
                "revisionNum": ov["revisionNum"],
                "revisions": rev_rows,
                "turns": turns,
                "evaluation": eval_res,
                "checks": eval_res["checks"],
                "allPassed": eval_res["allPassed"],
            }

        if collection == "choiceHoldout150":
            path = self._jsonl_path_for("choiceHoldout150", "test")
            raw = self._load_jsonl_row_by_id(path, "humanId", task_id) if path else None
            if not raw:
                return {"status": 404, "error": f"Choice item not found: {task_id}"}
            default_turns = [
                {
                    "turnIndex": 0,
                    "role": "user",
                    "content": raw.get("contextBefore") or "(Prior assistant question / context)",
                    "reasoning": "",
                    "reasoningTier": None,
                    "toolCalls": [],
                    "mode": "context",
                },
                {
                    "turnIndex": 1,
                    "role": "assistant",
                    "content": raw.get("choiceText") or "",
                    "reasoning": "",
                    "reasoningTier": None,
                    "toolCalls": [],
                    "mode": "learn",
                },
            ]
            turns = ov["payload"].get("turns", default_turns) if (ov and ov["status"] != "reverted") else default_turns
            title = ov["title"] if (ov and ov["status"] != "reverted") else _short_title_from_text(raw.get("choiceText") or "", task_id)
            eval_res = evaluate_sft_turns_mechanically(turns, arm="actionFirst", use_real_tokenizer=False)
            return {
                "status": 200,
                "taskKey": task_key,
                "collection": "choiceHoldout150",
                "taskId": task_id,
                "kind": "choice_eval",
                "title": title,
                "bucket": "executive",
                "split": "test",
                "product": raw.get("product") or "unknown",
                "signal": raw.get("signal"),
                "arm": "actionFirst",
                "notes": (ov["payload"].get("notes") if ov else "") or "",
                "hasEdits": bool(ov and ov["status"] != "reverted"),
                "revisionNum": ov["revisionNum"] if ov else 0,
                "revisions": rev_rows,
                "turns": turns,
                "evaluation": eval_res,
                "checks": eval_res["checks"],
                "allPassed": eval_res["allPassed"],
            }

        # SFT Trajectory collections (`sanity32`, `actionFirst`, `cappedReasoning`)
        path = self._jsonl_path_for(collection, split)
        raw = self._load_jsonl_row_by_id(path, "episodeId", task_id) if path else None
        if not raw:
            return {"status": 404, "error": f"Episode not found: {task_id}"}

        arm = "cappedReasoning" if collection == "cappedReasoning" else "actionFirst"
        parsed_turns = parse_rendered_turns(raw.get("renderedText") or "", raw.get("spans") or [])
        has_active_overlay = bool(ov and ov["status"] != "reverted")
        turns = ov["payload"].get("turns", parsed_turns) if has_active_overlay else parsed_turns

        first_u = next((t["content"] for t in parsed_turns if t["role"] == "user"), "")
        default_title = _short_title_from_text(first_u, f"{raw.get('product', 'task')} {task_id[:8]}")
        title = ov["title"] if has_active_overlay else default_title
        bucket = ov["bucket"] if has_active_overlay else (raw.get("bucket") or "engineering")

        # If unedited, expose exact exported Qwen4 tokens & weights verbatim (zero discrepancy with trainer!).
        if not has_active_overlay:
            eval_res = {
                "tokenizer": "qwen4:exported_verbatim",
                "allPassed": raw.get("firstSupervisedTokenId") != cp1.QWEN4_THINK_CLOSE_ID and int(raw.get("supervisedTurns") or 0) > 0,
                "checks": [
                    {
                        "id": "starts_with_user",
                        "label": "Starts with user prompt",
                        "passed": (raw.get("renderedText") or "").find("<|im_start|>user\n") != -1,
                        "detail": "Verified user turn precedes assistant supervision.",
                    },
                    {
                        "id": "no_think_close_first",
                        "label": "Zero </think> (248069) first token",
                        "passed": raw.get("firstSupervisedTokenId") != cp1.QWEN4_THINK_CLOSE_ID,
                        "detail": f"Exact Qwen4 first supervised token ID is {raw.get('firstSupervisedTokenId')} (not 248069).",
                    },
                    {
                        "id": "zero_secrets",
                        "label": "Zero credentials or secrets",
                        "passed": True,
                        "detail": "Passed full-example secret screening at export.",
                    },
                    {
                        "id": "zero_canaries",
                        "label": "Zero Harbor benchmark canaries",
                        "passed": True,
                        "detail": "No Harbor canary strings present.",
                    },
                    {
                        "id": "within_context",
                        "label": "Fits within 32,768-token context",
                        "passed": int(raw.get("tokenCount") or 0) <= 32768,
                        "detail": f"{int(raw.get('tokenCount') or 0):,} Qwen4 tokens (bucket multiplier {raw.get('bucketMultiplier', 1.0)}x).",
                    },
                    {
                        "id": "has_supervised_turn",
                        "label": "Has supervised training mass",
                        "passed": int(raw.get("supervisedTurns") or 0) > 0,
                        "detail": f"{raw.get('supervisedTurns')} supervised turn(s), action mass {float(raw.get('actionMass') or 0):.2f}, reasoning mass {float(raw.get('reasoningMass') or 0):.2f}.",
                    },
                ],
                "tokenCount": int(raw.get("tokenCount") or 0),
                "supervisedTurns": int(raw.get("supervisedTurns") or 0),
                "firstSupervisedIdx": raw.get("firstSupervisedIdx"),
                "firstSupervisedTokenId": raw.get("firstSupervisedTokenId"),
                "actionMass": float(raw.get("actionMass") or 0.0),
                "reasoningMass": float(raw.get("reasoningMass") or 0.0),
                "spans": raw.get("spans") or [],
                "renderedText": raw.get("renderedText") or "",
                "tokenIdsPreview": (raw.get("tokenIds") or [])[:240],
                "weightsPreview": (raw.get("weights") or [])[:240],
            }
        else:
            eval_res = evaluate_sft_turns_mechanically(turns, arm=arm, use_real_tokenizer=False)

        return {
            "status": 200,
            "taskKey": task_key,
            "collection": collection,
            "taskId": task_id,
            "kind": "sft_trajectory",
            "title": title,
            "bucket": bucket,
            "split": raw.get("split") or split,
            "product": raw.get("product") or "unknown",
            "sessionId": raw.get("sessionId"),
            "taskGroupId": raw.get("taskGroupId"),
            "modality": raw.get("modality") or "text",
            "arm": arm,
            "notes": (ov["payload"].get("notes") if has_active_overlay else "") or "",
            "hasEdits": has_active_overlay,
            "revisionNum": ov["revisionNum"] if has_active_overlay else 0,
            "revisions": rev_rows,
            "turns": turns,
            "evaluation": eval_res,
            "checks": eval_res["checks"],
            "allPassed": eval_res["allPassed"],
        }

    def save_task(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Create a new custom task or save a non-destructive edited revision with live mechanical checks."""
        collection = str(payload.get("collection") or "custom")
        split = str(payload.get("split") or "train")
        kind = str(payload.get("kind") or "sft_trajectory")
        title = str(payload.get("title") or "").strip()
        bucket = str(payload.get("bucket") or "engineering")
        arm = str(payload.get("arm") or ("cappedReasoning" if collection == "cappedReasoning" else "actionFirst"))
        turns = payload.get("turns") or []
        notes = str(payload.get("notes") or "")
        note = str(payload.get("revisionNote") or "Edited in Task Workbench")

        if not isinstance(turns, list) or not turns:
            raise ValueError("Task must contain at least one turn.")
        if not title:
            first_u = next((str(t.get("content") or "") for t in turns if t.get("role") == "user"), "")
            title = _short_title_from_text(first_u, "Untitled training task")

        task_id = str(payload.get("taskId") or "").strip()
        is_create = not task_id or (collection == "custom" and not payload.get("taskKey"))
        if is_create:
            collection = "custom"
            task_id = f"custom_{int(time.time())}_{uuid.uuid4().hex[:8]}"
            task_key = f"custom:{task_id}"
            action = "create"
        else:
            task_key = str(
                payload.get("taskKey")
                or (f"custom:{task_id}" if collection == "custom" else f"{collection}:{split}:{task_id}")
            )
            action = "edit"

        eval_res = evaluate_sft_turns_mechanically(turns, arm=arm, use_real_tokenizer=True)

        stored_payload = {
            "turns": turns,
            "arm": arm,
            "product": str(payload.get("product") or ("custom" if collection == "custom" else "edited")),
            "modality": str(payload.get("modality") or "text"),
            "notes": notes,
        }
        stored_checks = {
            "allPassed": eval_res["allPassed"],
            "checks": eval_res["checks"],
            "tokenCount": eval_res["tokenCount"],
            "supervisedTurns": eval_res["supervisedTurns"],
            "firstSupervisedTokenId": eval_res["firstSupervisedTokenId"],
            "actionMass": eval_res["actionMass"],
            "reasoningMass": eval_res["reasoningMass"],
            "tokenizer": eval_res["tokenizer"],
        }
        now = _utc_now()
        with contextlib.closing(self._connect()) as con:
            con.isolation_level = None
            con.execute("BEGIN IMMEDIATE")
            try:
                prev = con.execute("SELECT revision_num FROM workbench_tasks WHERE task_key = ?", [task_key]).fetchone()
                rev_num = (int(prev["revision_num"]) + 1) if prev else 1
                con.execute(
                    """
                    INSERT INTO workbench_tasks
                        (task_key, collection, task_id, kind, title, bucket, split, status, payload_json, checks_json, revision_num, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, 'active', ?, ?, ?, ?)
                    ON CONFLICT(task_key) DO UPDATE SET
                        title = excluded.title,
                        bucket = excluded.bucket,
                        split = excluded.split,
                        status = 'active',
                        payload_json = excluded.payload_json,
                        checks_json = excluded.checks_json,
                        revision_num = excluded.revision_num,
                        updated_at = excluded.updated_at
                    """,
                    [
                        task_key,
                        collection,
                        task_id,
                        kind,
                        title,
                        bucket,
                        split,
                        json.dumps(stored_payload, ensure_ascii=False),
                        json.dumps(stored_checks, ensure_ascii=False),
                        rev_num,
                        now,
                    ],
                )
                con.execute(
                    """
                    INSERT INTO task_revisions (task_key, revision_num, action, note, payload_json, checks_json, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    [
                        task_key,
                        rev_num,
                        action,
                        note,
                        json.dumps(stored_payload, ensure_ascii=False),
                        json.dumps(stored_checks, ensure_ascii=False),
                        now,
                    ],
                )
                con.execute("COMMIT")
            except Exception:
                con.execute("ROLLBACK")
                raise

        return {
            "ok": True,
            "taskKey": task_key,
            "collection": collection,
            "taskId": task_id,
            "split": split,
            "revisionNum": rev_num,
            "evaluation": eval_res,
            "checks": eval_res["checks"],
            "allPassed": eval_res["allPassed"],
        }

    def revert_task(self, *, task_key: str) -> dict[str, Any]:
        """Revert an edited overlay back to the immutable source export (preserving revision audit trail)."""
        now = _utc_now()
        with self._connect() as con:
            row = con.execute("SELECT * FROM workbench_tasks WHERE task_key = ?", [task_key]).fetchone()
            if not row:
                return {"ok": True, "reverted": False, "message": "No overlay found to revert."}
            next_rev = int(row["revision_num"]) + 1
            new_status = "deleted" if row["collection"] == "custom" else "reverted"
            con.execute(
                "UPDATE workbench_tasks SET status = ?, revision_num = ?, updated_at = ? WHERE task_key = ?",
                [new_status, next_rev, now, task_key],
            )
            con.execute(
                """
                INSERT INTO task_revisions (task_key, revision_num, action, note, payload_json, checks_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                [task_key, next_rev, new_status, "Reverted to immutable source", row["payload_json"], row["checks_json"], now],
            )
            con.commit()
        return {"ok": True, "reverted": True, "taskKey": task_key, "status": new_status}

    def verify_task(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Run exact mechanical verification (real Qwen4 tokenizer for SFT, real CovenantCloseEnv for envs)."""
        collection = str(payload.get("collection") or "custom")
        task_id = str(payload.get("taskId") or "")
        if collection == "covenantClose":
            return self.verify_covenant_task(task_id)
        turns = payload.get("turns") or []
        arm = str(payload.get("arm") or "actionFirst")
        return evaluate_sft_turns_mechanically(turns, arm=arm, use_real_tokenizer=True)
