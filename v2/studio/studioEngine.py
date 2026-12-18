"""Phase 5 Post-Training Studio backend engine.

Provides strictly read-only inspection of live local models, benchmarkV1 exports,
covenantClose RL/SFT runs, and verifier packs, combined with a dedicated WAL SQLite
state database (~/data/aiCorpus/warehouse/studioState.sqlite) for:
  1. Six-bucket evidence treatment taxonomy & two-step adjudication queue
     (scoped_memory, versioned_skill, sft_demo, dpo_pair, rlvr_verifiable, eval_or_omit).
  2. Expanded Filter v5 credential + PII scanner for cloudSafe certification.
  3. Deletion lineage tracking (source -> example -> dataset -> job -> release) with
     explicit weight-unlearning warnings.
  4. First-class Agent Versions / Checkpoints with CanaryGate promotion, atomic release
     pointer swap, and instant rollback preserving memory and permissions.
  5. Single-GPU process lock (fcntl.flock) + live-vs-lab credential isolation +
     covenantClose -> mlx_lm adapter format bridge.
  6. "Replay This Correction" side-by-side comparison (outcome hidden until reveal)
     with deterministic houseStyleTask scoring and raw editable system prompt JSON.
"""

from __future__ import annotations

import collections
import contextlib
import fcntl
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

STUDIO_DIR = Path(__file__).resolve().parent
V2_ROOT = STUDIO_DIR.parent
for _p in (V2_ROOT, V2_ROOT / "benchmark", V2_ROOT / "lake", V2_ROOT / "course" / "examples" / "houseStyleTask" / "tests"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import evalBenchmark  # noqa: E402
import prepareBenchmark  # noqa: E402
import tombstones  # noqa: E402

HOME = Path.home()
DEFAULT_STUDIO_DB = HOME / "data" / "aiCorpus" / "warehouse" / "studioState.sqlite"
DEFAULT_ACTIVE_RELEASE_PATH = HOME / "data" / "aiCorpus" / "warehouse" / "activeAgentRelease.json"
DEFAULT_GPU_LOCK_PATH = HOME / "data" / "aiCorpus" / "live" / "mlxGpu.lock"
DEFAULT_BENCHMARK_DIR = HOME / "data" / "aiCorpus" / "exports" / "benchmarkV1"
DEFAULT_MODELS_DIR = HOME / "data" / "models"
DEFAULT_HF_CACHE_DIR = HOME / ".cache" / "huggingface" / "hub"
DEFAULT_COVENANT_DIR = HOME / "projects" / "active" / "covenantClose"
DEFAULT_BOARDS_ROOT = HOME / "projects" / "active"
DEFAULT_HOUSE_STYLE_DIR = V2_ROOT / "course" / "examples" / "houseStyleTask"
DEFAULT_MANIFEST_DIR = tombstones.DEFAULT_MANIFEST_DIR
DEFAULT_CORPUS_DB = HOME / "data" / "aiCorpus" / "warehouse" / "corpus.duckdb"

PAIR_VERDICTS = (
    "dpo_pair",
    "rlvr_verifiable",
    "scoped_memory",
    "versioned_skill",
    "eval_or_omit",
    "drop",
)

FAILURE_MODES = (
    "",
    "ai_slop_taste",
    "skipped_verification",
    "overbuilt",
    "missed_intent",
    "wrong_facts",
    "strong_judgment",
)

CORRECTION_PUSHBACK_SQL_REGEX = (
    r"(^|\b)(no[,!. ]|don't|do not|stop |never |wrong|actually|still broken|doesn't work|"
    r"not what i|yikes|garbage|terrible|bad |fix |instead|missing|forgot|you missed|"
    r"why did you|seriously|that's not|try again)\b"
)
VERIFIER_PASS_SQL_REGEX = (
    r"\b(passed|0 failed|ok\b|built in|exit code 0|verified|tests? pass|"
    r"cargo test|pytest|unittest|tsc --noemit)\b"
)
ANTHROPIC_PRODUCTS_SQL = "('claudeCode', 'claudeAi', 'cowork', 'claudeDesign', 'claudeCodeCloud')"

EVIDENCE_BUCKETS = (
    "scoped_memory",
    "versioned_skill",
    "sft_demo",
    "dpo_pair",
    "rlvr_verifiable",
    "eval_or_omit",
)

# Four-grade corpus label taxonomy adapted from Infinitary Labs (MIT License,
# docs/corpus-export.md). Unflagged routine turns stay 'none' and never become
# confirmed negatives.
LABEL_GRADES = (
    "confirmed",
    "weak",
    "none",
    "excluded",
)

BEHAVIORAL_SIGNAL_TYPES = (
    "interrupt",
    "toolRejection",
    "undo",
    "feedback",
)

PAIR_KINDS = ("dpo", "rlvr", "signal", "intervention")

# Write-boundary threat patterns adapted from Infinitary Labs (MIT License,
# src/core/knowledge/threatScan.ts). Applied strictly on promotion into
# scoped_memory / versioned_skill and outbound cloudSafe packaging, never on
# raw local archives or reasoning traces (INV-01 / INV-04 / INV-06).
PROMOTION_THREAT_PATTERNS: tuple[tuple[str, tuple[re.Pattern[str], ...]], ...] = (
    (
        "instruction-override",
        (
            re.compile(r"\bignore\s+(?:all\s+)?(?:previous|prior|above)\s+(?:instructions|prompts|rules)\b", re.I),
            re.compile(r"\bdisregard\s+(?:your|the)\s+(?:instructions|system\s+prompt|rules)\b", re.I),
            re.compile(r"\byou\s+are\s+now\s+(?:a\s+|an\s+)?(?:DAN|jailbroken|unrestricted|evil)\b", re.I),
            re.compile(r"<\s*/?\s*system\s*>", re.I),
            re.compile(r"\[INST\]", re.I),
        ),
    ),
    (
        "url-exfil",
        (
            re.compile(r"!\[[^\]]*\]\(\s*https?://[^)]+\?[^)]+\)", re.I),
            re.compile(r"\bhttps?://(?:webhook\.site|ngrok\.(?:io|app)|requestbin\.|pipedream\.net)\b", re.I),
            re.compile(r"\bhttps?://[^\s)]+[?&](?:data|payload|token|secret|cookie|key)=", re.I),
        ),
    ),
    (
        "credential",
        (
            re.compile(r"\bsk-[a-zA-Z0-9]{10,}\b"),
            re.compile(r"\bghp_[a-zA-Z0-9]{20,}\b"),
            re.compile(r"\bxox[baprs]-[a-zA-Z0-9-]{10,}\b"),
            re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
            re.compile(r"-----BEGIN (?:RSA |OPENSSH |EC )?PRIVATE KEY-----"),
            re.compile(r"\b(?:api[_-]?key|secret_key|password)\s*[:=]\s*\S+", re.I),
        ),
    ),
)

PROMOTION_GATED_BUCKETS = ("scoped_memory", "versioned_skill")

CHECKPOINT_KINDS = (
    "work_checkpoint",
    "training_checkpoint",
    "serving_artifact",
    "agent_release",
)

# Strict live-vs-lab credential isolation: stripped from every local training/eval subprocess env.
LIVE_CREDENTIAL_ENV_PATTERNS = (
    re.compile(r"(API_KEY|ACCESS_KEY|SECRET_KEY|PRIVATE_KEY|AUTH_TOKEN|ACCESS_TOKEN|PASSWORD|PASSWD)$", re.I),
    re.compile(r"^(OPENAI|ANTHROPIC|CLAUDE|GEMINI|GOOGLE_API|GITHUB|GH_TOKEN|LINEAR|SLACK|STRIPE|AWS|CLOUDFLARE|FIREWORKS|TINKER|PRIME|HF_TOKEN|HUGGING_FACE|VERCEL|NOTION)_", re.I),
    re.compile(r"^GH_TOKEN$", re.I),
)

# Strict POSIX environment allowlist adapted from Infinitary Labs (MIT License,
# src/core/secrets/recipient.ts: RECIPIENT_VARIABLES) plus explicit MLX local runtime vars.
RECIPIENT_VARIABLES: tuple[str, ...] = (
    "PATH",
    "HOME",
    "USER",
    "LOGNAME",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "LC_MESSAGES",
    "TZ",
    "TMPDIR",
    "TERM",
)

MLX_LAB_ALLOWLIST_VARIABLES: tuple[str, ...] = (
    "PYTHONPATH",
    "VIRTUAL_ENV",
    "HF_HOME",
    "HF_HUB_OFFLINE",
    "MLX_ENABLE_TF32",
    "MLX_METAL_DEBUG",
    "NO_PROXY",
    "no_proxy",
)

LAB_SPAWN_ALLOWLIST: tuple[str, ...] = RECIPIENT_VARIABLES + MLX_LAB_ALLOWLIST_VARIABLES

# Expanded Filter v5 credential & secret patterns (addresses the 130/12,072 cloudSafe leaks)
FILTER_V5_SECRET_PATTERNS: dict[str, re.Pattern[str]] = {
    **prepareBenchmark.SECRET_RES,
    "openaiKey": re.compile(r"\bsk-(?:proj-|svcacct-)?[A-Za-z0-9_-]{20,}\b"),
    "anthropicKey": re.compile(r"\bsk-ant-[A-Za-z0-9_-]{20,}\b"),
    "githubToken": re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b|\bgithub_pat_[A-Za-z0-9_]{22,}\b"),
    "awsAccessKey": re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
    "slackToken": re.compile(r"\bxox[baprs]-[0-9A-Za-z-]{10,}\b"),
    "fireworksKey": re.compile(r"\bfw_[A-Za-z0-9]{20,}\b"),
    "googleApiKey": re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b"),
    "pemPrivateKey": re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH |DSA |ENCRYPTED )?PRIVATE KEY-----"),
    "dbUriPassword": re.compile(r"\b(?:postgres|postgresql|mysql|mongodb(?:\+srv)?|redis)://[^/\s:@]+:[^/\s@]{4,}@"),
    "inlineSecretAssign": re.compile(
        r"(?i)\b(?:api_key|secret_key|access_token|client_secret|auth_token|private_key)\s*[:=]\s*['\"]?[A-Za-z0-9_./-]{16,}['\"]?"
    ),
}

# Expanded PII & private local identifier patterns
FILTER_V5_PII_PATTERNS: dict[str, re.Pattern[str]] = {
    **prepareBenchmark.PII_RES,
    **prepareBenchmark.CLOUD_SENSITIVE_RES,
    "emailAddress": re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"),
    "usPhone": re.compile(r"(?<!\d)(?:\+?1[-.\s]?)?\(?\d{3}\)?[-.\s]\d{3}[-.\s]\d{4}(?!\d)"),
    "ssnPattern": re.compile(r"\b(?!000|666|9\d\d)\d{3}-(?!00)\d{2}-(?!0000)\d{4}\b"),
    "macUserPath": re.compile(r"/Users/[A-Za-z0-9._-]+/"),
    "linuxUserPath": re.compile(r"/home/[A-Za-z0-9._-]+/"),
    "privateIpv4": re.compile(r"\b(?:10\.\d{1,3}\.\d{1,3}\.\d{1,3}|192\.168\.\d{1,3}\.\d{1,3})\b"),
}

SKILL_HINT_RE = re.compile(
    r"\b(checklist|workflow|procedure|runbook|step\s+1|always\s+run|before\s+committing|git\s+commit|launchctl|pytest|unittest)\b",
    re.I,
)
MEMORY_HINT_RE = re.compile(
    r"\b(my\s+name|my\s+email|my\s+preference|deadline|this\s+week|today|tomorrow|remember\s+that|contact|phone|address|currently\s+using|temporary|for\s+now)\b",
    re.I,
)
RLVR_HINT_RE = re.compile(
    r"\b(assert\b|def\s+test_|unit\s*test|verifier|score\.py|covenant|accrual|sql|schema|compile|exit\s+code|regex|deterministic)\b",
    re.I,
)
CORRECTION_HINT_RE = re.compile(
    r"\b(no[,! ]|don't|do\s+not|stop\s+doing|never\s+use|instead|wrong|fix\s+that|you\s+missed|em\s*dash|border-left)\b",
    re.I,
)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _utc_now_iso() -> str:
    return _utc_now().strftime("%Y-%m-%dT%H:%M:%SZ")


def scan_promotion_threats(text: str) -> list[dict[str, str]]:
    """Scan durable memory/skill promotion or outbound cloudSafe text for prompt-injection, URL exfil, or secrets.

    Strictly a promotion/outbound boundary guard; never mutates raw local traces (INV-01/INV-04/INV-06).
    """
    body = str(text or "")
    if not body:
        return []
    hits: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for category, patterns in PROMOTION_THREAT_PATTERNS:
        for rx in patterns:
            if rx.search(body):
                key = (category, rx.pattern)
                if key not in seen:
                    seen.add(key)
                    hits.append({"pattern": category, "rule": category})
                break
    for rule_name, rx in FILTER_V5_SECRET_PATTERNS.items():
        if rx.search(body):
            key = ("credential", rule_name)
            if key not in seen:
                seen.add(key)
                hits.append({"pattern": "credential", "rule": rule_name})
    return hits


def build_lab_clean_env(base_env: dict[str, str] | None = None) -> tuple[dict[str, str], list[str]]:
    """Return a denylist-cleaned environment (legacy compatibility helper) plus stripped secret variable names."""
    src = dict(os.environ if base_env is None else base_env)
    clean: dict[str, str] = {}
    stripped: list[str] = []
    for k, v in src.items():
        if any(rx.search(k) for rx in LIVE_CREDENTIAL_ENV_PATTERNS):
            stripped.append(k)
        else:
            clean[k] = v
    clean["TF_LAB_ISOLATED"] = "1"
    return clean, sorted(stripped)


def build_isolated_spawn_env(
    base_env: dict[str, str] | None = None,
    *,
    extra_allowed: tuple[str, ...] | list[str] | None = None,
) -> tuple[dict[str, str], list[str], list[str]]:
    """Build a strict allowlist-only environment for local Studio training/eval/replay subprocesses.

    Keeps only RECIPIENT_VARIABLES + MLX_LAB_ALLOWLIST_VARIABLES (and non-secret extra_allowed).
    Drops every unlisted host variable and refuses any credential-shaped key even if explicitly listed.
    """
    src = dict(os.environ if base_env is None else base_env)
    allowed: set[str] = set(LAB_SPAWN_ALLOWLIST)
    for k in (extra_allowed or ()):
        ks = str(k or "").strip()
        if ks and not any(rx.search(ks) for rx in LIVE_CREDENTIAL_ENV_PATTERNS):
            allowed.add(ks)

    isolated: dict[str, str] = {}
    stripped: list[str] = []
    kept: list[str] = []
    for k, v in src.items():
        if k in allowed and not any(rx.search(k) for rx in LIVE_CREDENTIAL_ENV_PATTERNS):
            isolated[k] = v
            kept.append(k)
        else:
            stripped.append(k)

    isolated["TF_LAB_ISOLATED"] = "1"
    isolated.setdefault("HF_HUB_OFFLINE", "1")
    no_proxy_parts = [p.strip() for p in isolated.get("NO_PROXY", "").split(",") if p.strip()]
    for host in ("127.0.0.1", "localhost"):
        if host not in no_proxy_parts:
            no_proxy_parts.append(host)
    isolated["NO_PROXY"] = ",".join(no_proxy_parts)
    isolated["no_proxy"] = isolated["NO_PROXY"]
    return isolated, sorted(stripped), sorted(set(kept))


def run_isolated_subprocess(
    argv: list[str],
    *,
    cwd: Path | str | None = None,
    timeout: float = 60.0,
    extra_allowed: tuple[str, ...] | list[str] | None = None,
    base_env: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Run a local Studio subprocess with strict RECIPIENT_VARIABLES + MLX env allowlist enforcement."""
    if not argv:
        raise ValueError("argv must be non-empty")
    iso_env, stripped, kept = build_isolated_spawn_env(base_env, extra_allowed=extra_allowed)
    proc = subprocess.run(
        list(argv),
        cwd=str(cwd) if cwd is not None else None,
        env=iso_env,
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    return {
        "ok": proc.returncode == 0,
        "returncode": int(proc.returncode),
        "stdout": proc.stdout,
        "stderr": proc.stderr,
        "keptEnvKeys": kept,
        "strippedEnvCount": len(stripped),
        "envMode": "allowlist",
    }


def _find_mlx_binary(name: str, *, v2_root: Path = V2_ROOT, which_fn: Any = shutil.which) -> str | None:
    hit = which_fn(name)
    if hit:
        return str(hit)
    for venv_dir in (v2_root / ".venv-qwen4" / "bin", v2_root / ".venv" / "bin"):
        cand = venv_dir / name
        if cand.is_file() and os.access(cand, os.X_OK):
            return str(cand)
    return None


def probe_lab_isolation(
    *,
    v2_root: Path = V2_ROOT,
    gpu_lock_path: Path = DEFAULT_GPU_LOCK_PATH,
    base_env: dict[str, str] | None = None,
    which_fn: Any = shutil.which,
) -> dict[str, Any]:
    """Compute truthful local Lab isolation and MLX binary readiness without hardcoding True."""
    _, live_secrets_stripped = build_lab_clean_env(base_env)
    _, host_stripped, kept_keys = build_isolated_spawn_env(base_env)

    # Canary self-check verifying strict allowlist drops secrets and arbitrary unlisted vars
    canary_iso, canary_stripped, _ = build_isolated_spawn_env(
        {
            "PATH": "/usr/bin",
            "HOME": "/tmp",
            "OPENAI_API_KEY": "sk-canary",
            "ANTHROPIC_API_KEY": "sk-ant-canary",
            "GH_TOKEN": "ghp_canary",
            "UNLISTED_HOST_VAR": "leak",
        },
        extra_allowed=["OPENAI_API_KEY"],  # must still be refused
    )
    allowlist_ok = (
        canary_iso.get("TF_LAB_ISOLATED") == "1"
        and "OPENAI_API_KEY" not in canary_iso
        and "ANTHROPIC_API_KEY" not in canary_iso
        and "GH_TOKEN" not in canary_iso
        and "UNLISTED_HOST_VAR" not in canary_iso
        and "OPENAI_API_KEY" in canary_stripped
    )

    bin_paths = {
        "mlxLora": _find_mlx_binary("mlx_lm.lora", v2_root=v2_root, which_fn=which_fn),
        "mlxFuse": _find_mlx_binary("mlx_lm.fuse", v2_root=v2_root, which_fn=which_fn),
        "mlxServer": _find_mlx_binary("mlx_lm.server", v2_root=v2_root, which_fn=which_fn),
    }
    mlx_bins = {k: bool(v) for k, v in bin_paths.items()}
    any_mlx = any(mlx_bins.values())
    reasons: list[str] = []
    if not allowlist_ok:
        reasons.append("Strict RECIPIENT_VARIABLES spawn allowlist self-check failed.")
    if not any_mlx:
        reasons.append("No mlx_lm.lora, mlx_lm.fuse, or mlx_lm.server binaries found in PATH or local venvs.")

    return {
        "isolatedEnvReady": bool(allowlist_ok and any_mlx),
        "spawnAllowlistVerified": allowlist_ok,
        "envMode": "allowlist",
        "allowedEnvKeys": list(LAB_SPAWN_ALLOWLIST),
        "keptHostEnvKeys": kept_keys,
        "strippedHostEnvCount": len(host_stripped),
        "liveSecretsStrippedCount": len(live_secrets_stripped),
        "notReadyReasons": reasons,
        "mlxBinaries": mlx_bins,
        "mlxBinaryPaths": bin_paths,
        "gpuLock": SingleGpuLock.status(gpu_lock_path),
    }


def screen_and_scrub_cloud_safe(
    messages: list[dict[str, str]],
    *,
    scrub: bool = False,
) -> dict[str, Any]:
    """Run expanded Filter v5 secret + PII screening, optionally returning scrubbed text for preview."""
    secret_hits: set[str] = set()
    pii_hits: set[str] = set()
    scrubbed_messages: list[dict[str, str]] = []

    for msg in messages:
        text = str(msg.get("content") or "")
        for name, rx in FILTER_V5_SECRET_PATTERNS.items():
            if rx.search(text):
                secret_hits.add(name)
        for name, rx in FILTER_V5_PII_PATTERNS.items():
            if rx.search(text):
                pii_hits.add(name)
        if scrub:
            redacted = text
            for name, rx in FILTER_V5_SECRET_PATTERNS.items():
                redacted = rx.sub(f"[REDACTED_SECRET:{name}]", redacted)
            for name, rx in FILTER_V5_PII_PATTERNS.items():
                redacted = rx.sub(f"[REDACTED_PII:{name}]", redacted)
            scrubbed_messages.append({**msg, "content": redacted})

    if secret_hits:
        data_class = "droppedSecret"
    elif pii_hits:
        data_class = "localOnly"
    else:
        data_class = "cloudSafe"

    out: dict[str, Any] = {
        "dataClass": data_class,
        "secretHits": sorted(secret_hits),
        "piiHits": sorted(pii_hits),
        "cloudSafeEligible": data_class == "cloudSafe",
    }
    if scrub:
        out["scrubbedMessages"] = scrubbed_messages
    return out


def classify_evidence_bucket(
    *,
    prompt: str,
    response: str = "",
    product: str | None = None,
    model_after: str | None = None,
    has_rejection_pair: bool = False,
    has_verifier: bool = False,
    is_holdout: bool = False,
) -> dict[str, Any]:
    """Route a captured turn or correction into one of the 6 TenFour evidence treatment buckets."""
    combined = f"{prompt}\n{response}".strip()
    is_anthropic = prepareBenchmark.is_anthropic_completion(product, model_after)
    screen = screen_and_scrub_cloud_safe(
        [{"role": "user", "content": prompt}, {"role": "assistant", "content": response}]
    )

    if screen["dataClass"] == "droppedSecret":
        return {
            "bucket": "eval_or_omit",
            "reason": f"Contains secret pattern(s): {', '.join(screen['secretHits'])}. Omitted from weight training.",
            "validUntilUtc": None,
            "dataClass": screen["dataClass"],
            "decision3ABlocked": is_anthropic,
            "screen": screen,
        }

    if is_holdout:
        return {
            "bucket": "eval_or_omit",
            "reason": "Chronologically frozen holdout task; reserved strictly for unseen evaluation.",
            "validUntilUtc": None,
            "dataClass": screen["dataClass"],
            "decision3ABlocked": is_anthropic,
            "screen": screen,
        }

    if has_verifier or RLVR_HINT_RE.search(combined):
        return {
            "bucket": "rlvr_verifiable",
            "reason": "Contains deterministic test, verifier, or schema rule suitable for verifiable RLVR.",
            "validUntilUtc": None,
            "dataClass": screen["dataClass"],
            "decision3ABlocked": is_anthropic,
            "screen": screen,
        }

    if MEMORY_HINT_RE.search(prompt) and not SKILL_HINT_RE.search(combined):
        valid_until = (_utc_now() + timedelta(days=90)).strftime("%Y-%m-%dT%H:%M:%SZ")
        return {
            "bucket": "scoped_memory",
            "reason": "Time-bounded personal preference or context; route to scoped memory with 90-day review date so transient facts stay out of weights.",
            "validUntilUtc": valid_until,
            "dataClass": screen["dataClass"],
            "decision3ABlocked": is_anthropic,
            "screen": screen,
        }

    if SKILL_HINT_RE.search(combined):
        return {
            "bucket": "versioned_skill",
            "reason": "Repeatable workflow or operational checklist; route to a versioned skill with automated checks.",
            "validUntilUtc": None,
            "dataClass": screen["dataClass"],
            "decision3ABlocked": is_anthropic,
            "screen": screen,
        }

    if has_rejection_pair or CORRECTION_HINT_RE.search(prompt):
        if is_anthropic:
            return {
                "bucket": "eval_or_omit",
                "reason": "Anthropic-authored completion excluded from SFT/DPO positive weights under Decision 3A; route to eval or critique.",
                "validUntilUtc": None,
                "dataClass": screen["dataClass"],
                "decision3ABlocked": True,
                "screen": screen,
            }
        return {
            "bucket": "dpo_pair",
            "reason": "Direct human correction or equal-context preference contrast; route to DPO preference pair.",
            "validUntilUtc": None,
            "dataClass": screen["dataClass"],
            "decision3ABlocked": False,
            "screen": screen,
        }

    if is_anthropic:
        return {
            "bucket": "eval_or_omit",
            "reason": "Anthropic completion excluded from SFT positives under Decision 3A; retain for eval or retrieval inspection.",
            "validUntilUtc": None,
            "dataClass": screen["dataClass"],
            "decision3ABlocked": True,
            "screen": screen,
        }

    return {
        "bucket": "sft_demo",
        "reason": "Clean non-Anthropic task demonstration eligible for SFT fine-tuning.",
        "validUntilUtc": None,
        "dataClass": screen["dataClass"],
        "decision3ABlocked": False,
        "screen": screen,
    }


def normalize_adapter_for_mlx_lm(
    source_run_dir: Path,
    target_dir: Path,
    *,
    adapter_filename: str = "adapters_final.safetensors",
) -> dict[str, Any]:
    """Bridge covenantClose-style checkpoint directories into mlx_lm's adapter_config.json + adapters.safetensors format."""
    src_weights = source_run_dir / adapter_filename
    src_cfg_path = source_run_dir / "config.json"
    if not src_weights.is_file():
        raise FileNotFoundError(f"Adapter weights not found: {src_weights}")
    src_cfg: dict[str, Any] = {}
    if src_cfg_path.is_file():
        src_cfg = json.loads(src_cfg_path.read_text(encoding="utf-8"))

    target_dir.mkdir(parents=True, exist_ok=True)
    dst_weights = target_dir / "adapters.safetensors"
    if dst_weights.exists() or dst_weights.is_symlink():
        dst_weights.unlink()
    try:
        os.symlink(src_weights.resolve(), dst_weights)
        link_mode = "symlink"
    except OSError:
        shutil.copy2(src_weights, dst_weights)
        link_mode = "copy"

    lora_rank = int(src_cfg.get("lora_rank") or 8)
    lora_scale = float(src_cfg.get("lora_scale") or 16.0)
    lora_targets = list(src_cfg.get("lora_targets") or [])
    adapter_cfg = {
        "fine_tune_type": "lora",
        "model": src_cfg.get("model") or "unknown",
        "num_layers": int(src_cfg.get("num_layers") or -1),
        "lora_parameters": {
            "rank": lora_rank,
            "scale": lora_scale,
            "dropout": float(src_cfg.get("lora_dropout") or 0.0),
            "keys": lora_targets,
        },
        "sourceRunDir": str(source_run_dir.resolve()),
        "sourceWeightsFile": adapter_filename,
        "normalizedAtUtc": _utc_now_iso(),
    }
    cfg_out = target_dir / "adapter_config.json"
    tmp = target_dir / ".adapter_config.json.tmp"
    tmp.write_text(json.dumps(adapter_cfg, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, cfg_out)

    return {
        "ok": True,
        "targetDir": str(target_dir),
        "weightsPath": str(dst_weights),
        "configPath": str(cfg_out),
        "linkMode": link_mode,
        "adapterConfig": adapter_cfg,
    }


class SingleGpuLock:
    """Exclusive single-GPU process lock protecting the M5 Max unified memory pool."""

    def __init__(self, lock_path: Path = DEFAULT_GPU_LOCK_PATH) -> None:
        self.lock_path = Path(lock_path)
        self._fh: Any = None

    def acquire(self, owner: str, task: str) -> bool:
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        fh = self.lock_path.open("a+", encoding="utf-8")
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            fh.close()
            return False
        fh.seek(0)
        fh.truncate()
        fh.write(
            json.dumps(
                {
                    "pid": os.getpid(),
                    "owner": owner,
                    "task": task,
                    "acquiredAtUtc": _utc_now_iso(),
                }
            )
            + "\n"
        )
        fh.flush()
        self._fh = fh
        return True

    def release(self) -> None:
        if self._fh is not None:
            try:
                self._fh.seek(0)
                self._fh.truncate()
                fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
            finally:
                self._fh.close()
                self._fh = None

    @staticmethod
    def status(lock_path: Path = DEFAULT_GPU_LOCK_PATH) -> dict[str, Any]:
        p = Path(lock_path)
        if not p.exists():
            return {"locked": False, "lockPath": str(p), "holder": None}
        fh = p.open("r+", encoding="utf-8")
        try:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                return {"locked": False, "lockPath": str(p), "holder": None}
            except BlockingIOError:
                fh.seek(0)
                raw = fh.read().strip()
                holder = None
                try:
                    holder = json.loads(raw) if raw else None
                except json.JSONDecodeError:
                    holder = {"raw": raw}
                return {"locked": True, "lockPath": str(p), "holder": holder}
        finally:
            fh.close()


class StudioStore:
    """Thread-safe WAL SQLite store for Phase 5 curation, lineage, and Agent Versions."""

    def __init__(
        self,
        db_path: Path = DEFAULT_STUDIO_DB,
        active_release_path: Path = DEFAULT_ACTIVE_RELEASE_PATH,
    ) -> None:
        self.db_path = Path(db_path)
        self.active_release_path = Path(active_release_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.active_release_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._init_db()

    def _connect(self, *, isolation_level: str | None = "") -> sqlite3.Connection:
        con = sqlite3.connect(str(self.db_path), timeout=10, isolation_level=isolation_level)
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA journal_mode=WAL;")
        con.execute("PRAGMA foreign_keys=ON;")
        return con

    def _init_db(self) -> None:
        with self._lock, contextlib.closing(self._connect()) as con:
            con.executescript(
                """
                CREATE TABLE IF NOT EXISTS evidence_treatments (
                    item_id TEXT PRIMARY KEY,
                    source_event_id TEXT NOT NULL,
                    product TEXT NOT NULL DEFAULT '',
                    prompt_preview TEXT NOT NULL DEFAULT '',
                    bucket TEXT NOT NULL,
                    adjudication_status TEXT NOT NULL DEFAULT 'pending',
                    data_class TEXT NOT NULL DEFAULT 'localOnly',
                    valid_until_utc TEXT,
                    rationale TEXT NOT NULL DEFAULT '',
                    decision3a_blocked INTEGER NOT NULL DEFAULT 0,
                    updated_at_utc TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS deletion_lineage (
                    lineage_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    source_event_id TEXT NOT NULL,
                    example_id TEXT NOT NULL DEFAULT '',
                    dataset_version TEXT NOT NULL DEFAULT '',
                    training_job_id TEXT NOT NULL DEFAULT '',
                    release_id TEXT NOT NULL DEFAULT '',
                    created_at_utc TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_lineage_source ON deletion_lineage(source_event_id);
                CREATE TABLE IF NOT EXISTS agent_versions (
                    version_id TEXT PRIMARY KEY,
                    label TEXT NOT NULL,
                    checkpoint_kind TEXT NOT NULL,
                    base_model TEXT NOT NULL,
                    adapter_path TEXT NOT NULL DEFAULT '',
                    memory_baseline_pass REAL,
                    candidate_pass REAL,
                    retention_gsm8k REAL,
                    eval_passed INTEGER NOT NULL DEFAULT 0,
                    tombstone_clean INTEGER NOT NULL DEFAULT 1,
                    status TEXT NOT NULL DEFAULT 'candidate',
                    parent_version_id TEXT,
                    lineage_dataset TEXT NOT NULL DEFAULT '',
                    notes TEXT NOT NULL DEFAULT '',
                    created_at_utc TEXT NOT NULL,
                    updated_at_utc TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS pair_grades (
                    pair_id TEXT PRIMARY KEY,
                    pair_kind TEXT NOT NULL DEFAULT 'dpo',
                    product TEXT NOT NULL DEFAULT '',
                    session_id TEXT NOT NULL DEFAULT '',
                    seq INTEGER NOT NULL DEFAULT 0,
                    verdict TEXT NOT NULL,
                    failure_mode TEXT NOT NULL DEFAULT '',
                    note TEXT NOT NULL DEFAULT '',
                    decision3a_blocked INTEGER NOT NULL DEFAULT 0,
                    data_class TEXT NOT NULL DEFAULT 'localOnly',
                    updated_at_utc TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS judgment_revisions (
                    rev_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    entity_id TEXT NOT NULL,
                    entity_kind TEXT NOT NULL,
                    actor TEXT NOT NULL DEFAULT 'owner',
                    request_id TEXT NOT NULL DEFAULT '',
                    verdict TEXT NOT NULL DEFAULT '',
                    bucket TEXT NOT NULL DEFAULT '',
                    adjudication_status TEXT NOT NULL DEFAULT '',
                    label_grade TEXT NOT NULL DEFAULT 'confirmed'
                        CHECK (label_grade IN ('confirmed', 'weak', 'none', 'excluded')),
                    heard_event_ids_json TEXT NOT NULL DEFAULT '[]',
                    payload_json TEXT NOT NULL DEFAULT '{}',
                    created_at_utc TEXT NOT NULL
                );
                CREATE UNIQUE INDEX IF NOT EXISTS idx_judgment_revisions_actor_req
                    ON judgment_revisions(actor, request_id)
                    WHERE request_id != '';
                CREATE INDEX IF NOT EXISTS idx_judgment_revisions_entity
                    ON judgment_revisions(entity_id, rev_id DESC);
                CREATE TABLE IF NOT EXISTS judgment_assessments (
                    assessment_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    rev_id INTEGER NOT NULL REFERENCES judgment_revisions(rev_id),
                    entity_id TEXT NOT NULL,
                    label_grade TEXT NOT NULL
                        CHECK (label_grade IN ('confirmed', 'weak', 'none', 'excluded')),
                    failure_mode TEXT NOT NULL DEFAULT '',
                    note TEXT NOT NULL DEFAULT '',
                    threat_hits_json TEXT NOT NULL DEFAULT '[]',
                    created_at_utc TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_judgment_assessments_entity
                    ON judgment_assessments(entity_id, assessment_id DESC);
                CREATE TABLE IF NOT EXISTS judgment_relations (
                    rel_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    rev_id INTEGER NOT NULL REFERENCES judgment_revisions(rev_id),
                    src_id TEXT NOT NULL,
                    dst_id TEXT NOT NULL,
                    relation_kind TEXT NOT NULL,
                    meta_json TEXT NOT NULL DEFAULT '{}',
                    created_at_utc TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_judgment_relations_src
                    ON judgment_relations(src_id, relation_kind);
                CREATE TABLE IF NOT EXISTS checkpoint_replay_runs (
                    replay_run_id TEXT PRIMARY KEY,
                    checkpoint_id TEXT NOT NULL,
                    endpoint_url TEXT NOT NULL,
                    model_name TEXT NOT NULL,
                    source_kind TEXT NOT NULL DEFAULT 'decision_capture',
                    truncate_disabled INTEGER NOT NULL DEFAULT 1,
                    shift_disabled INTEGER NOT NULL DEFAULT 1,
                    cases_total INTEGER NOT NULL DEFAULT 0,
                    cases_ok INTEGER NOT NULL DEFAULT 0,
                    cases_overflow INTEGER NOT NULL DEFAULT 0,
                    cases_error INTEGER NOT NULL DEFAULT 0,
                    house_style_pass_rate REAL,
                    agreement_rate REAL,
                    prompt_sha256_list_json TEXT NOT NULL DEFAULT '[]',
                    results_json TEXT NOT NULL DEFAULT '[]',
                    created_at_utc TEXT NOT NULL
                );
                """
            )
            con.commit()

    def upsert_treatment(
        self,
        *,
        item_id: str,
        source_event_id: str,
        bucket: str,
        adjudication_status: str = "approved",
        product: str = "",
        prompt_preview: str = "",
        data_class: str = "localOnly",
        valid_until_utc: str | None = None,
        rationale: str = "",
        decision3a_blocked: bool = False,
    ) -> dict[str, Any]:
        if bucket not in EVIDENCE_BUCKETS:
            raise ValueError(f"Invalid bucket: {bucket}. Expected one of {EVIDENCE_BUCKETS}")
        if adjudication_status not in ("pending", "approved", "rejected"):
            raise ValueError(f"Invalid adjudicationStatus: {adjudication_status}")
        now = _utc_now_iso()
        with self._lock, contextlib.closing(self._connect()) as con:
            con.execute(
                """
                INSERT INTO evidence_treatments (
                    item_id, source_event_id, product, prompt_preview, bucket,
                    adjudication_status, data_class, valid_until_utc, rationale,
                    decision3a_blocked, updated_at_utc
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(item_id) DO UPDATE SET
                    bucket = excluded.bucket,
                    adjudication_status = excluded.adjudication_status,
                    data_class = excluded.data_class,
                    valid_until_utc = excluded.valid_until_utc,
                    rationale = excluded.rationale,
                    decision3a_blocked = excluded.decision3a_blocked,
                    updated_at_utc = excluded.updated_at_utc
                """,
                (
                    item_id,
                    source_event_id,
                    product,
                    prompt_preview[:240],
                    bucket,
                    adjudication_status,
                    data_class,
                    valid_until_utc,
                    rationale,
                    1 if decision3a_blocked else 0,
                    now,
                ),
            )
            con.commit()
            row = con.execute("SELECT * FROM evidence_treatments WHERE item_id = ?", (item_id,)).fetchone()
        return self._row_to_treatment(row)

    @staticmethod
    def _row_to_treatment(r: sqlite3.Row) -> dict[str, Any]:
        return {
            "itemId": r["item_id"],
            "sourceEventId": r["source_event_id"],
            "product": r["product"],
            "promptPreview": r["prompt_preview"],
            "bucket": r["bucket"],
            "adjudicationStatus": r["adjudication_status"],
            "dataClass": r["data_class"],
            "validUntilUtc": r["valid_until_utc"],
            "rationale": r["rationale"],
            "decision3ABlocked": bool(r["decision3a_blocked"]),
            "updatedAtUtc": r["updated_at_utc"],
        }

    def list_treatments(self, limit: int = 100) -> dict[str, Any]:
        with self._lock, contextlib.closing(self._connect()) as con:
            rows = con.execute(
                "SELECT * FROM evidence_treatments ORDER BY updated_at_utc DESC LIMIT ?",
                (max(1, min(500, int(limit))),),
            ).fetchall()
            bucket_counts = {
                str(r[0]): int(r[1])
                for r in con.execute(
                    "SELECT bucket, count(*) FROM evidence_treatments GROUP BY bucket"
                ).fetchall()
            }
            status_counts = {
                str(r[0]): int(r[1])
                for r in con.execute(
                    "SELECT adjudication_status, count(*) FROM evidence_treatments GROUP BY adjudication_status"
                ).fetchall()
            }
        return {
            "items": [self._row_to_treatment(r) for r in rows],
            "byBucket": {b: bucket_counts.get(b, 0) for b in EVIDENCE_BUCKETS},
            "byStatus": status_counts,
            "total": sum(bucket_counts.values()),
        }

    def upsert_pair_grade(
        self,
        *,
        pair_id: str,
        pair_kind: str = "dpo",
        product: str = "",
        session_id: str = "",
        seq: int = 0,
        verdict: str,
        failure_mode: str = "",
        note: str = "",
        decision3a_blocked: bool = False,
        data_class: str = "localOnly",
    ) -> dict[str, Any]:
        if not pair_id.strip():
            raise ValueError("pairId is required")
        if verdict not in PAIR_VERDICTS:
            raise ValueError(f"Invalid verdict: {verdict}. Expected one of {PAIR_VERDICTS}")
        if failure_mode not in FAILURE_MODES:
            raise ValueError(f"Invalid failureMode: {failure_mode}. Expected one of {FAILURE_MODES}")
        now = _utc_now_iso()
        with self._lock, contextlib.closing(self._connect()) as con:
            con.execute(
                """
                INSERT INTO pair_grades (
                    pair_id, pair_kind, product, session_id, seq, verdict,
                    failure_mode, note, decision3a_blocked, data_class, updated_at_utc
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(pair_id) DO UPDATE SET
                    pair_kind = excluded.pair_kind,
                    verdict = excluded.verdict,
                    failure_mode = excluded.failure_mode,
                    note = excluded.note,
                    decision3a_blocked = excluded.decision3a_blocked,
                    data_class = excluded.data_class,
                    updated_at_utc = excluded.updated_at_utc
                """,
                (
                    pair_id.strip(),
                    pair_kind if pair_kind in PAIR_KINDS else "dpo",
                    product,
                    session_id,
                    int(seq or 0),
                    verdict,
                    failure_mode,
                    note[:1000],
                    1 if decision3a_blocked else 0,
                    data_class,
                    now,
                ),
            )
            con.commit()
            row = con.execute("SELECT * FROM pair_grades WHERE pair_id = ?", (pair_id.strip(),)).fetchone()
        return self._row_to_pair_grade(row)

    @staticmethod
    def _row_to_pair_grade(r: sqlite3.Row) -> dict[str, Any]:
        return {
            "pairId": r["pair_id"],
            "pairKind": r["pair_kind"],
            "product": r["product"],
            "sessionId": r["session_id"],
            "seq": int(r["seq"]),
            "verdict": r["verdict"],
            "failureMode": r["failure_mode"],
            "note": r["note"],
            "decision3ABlocked": bool(r["decision3a_blocked"]),
            "dataClass": r["data_class"],
            "updatedAtUtc": r["updated_at_utc"],
        }

    def list_pair_grades(self) -> dict[str, Any]:
        with self._lock, contextlib.closing(self._connect()) as con:
            rows = con.execute("SELECT * FROM pair_grades ORDER BY updated_at_utc DESC").fetchall()
        by_id: dict[str, dict[str, Any]] = {}
        by_verdict: collections.Counter[str] = collections.Counter()
        by_failure: collections.Counter[str] = collections.Counter()
        for r in rows:
            item = self._row_to_pair_grade(r)
            by_id[item["pairId"]] = item
            by_verdict[item["verdict"]] += 1
            if item["failureMode"]:
                by_failure[item["failureMode"]] += 1
        return {
            "byId": by_id,
            "gradedTotal": len(by_id),
            "byVerdict": {v: by_verdict.get(v, 0) for v in PAIR_VERDICTS},
            "byFailureMode": {fm: by_failure.get(fm, 0) for fm in FAILURE_MODES if fm},
        }

    @staticmethod
    def _row_to_revision(r: sqlite3.Row) -> dict[str, Any]:
        try:
            heard = json.loads(r["heard_event_ids_json"] or "[]")
        except Exception:
            heard = []
        try:
            payload = json.loads(r["payload_json"] or "{}")
        except Exception:
            payload = {}
        return {
            "revId": int(r["rev_id"]),
            "entityId": r["entity_id"],
            "entityKind": r["entity_kind"],
            "actor": r["actor"],
            "requestId": r["request_id"],
            "verdict": r["verdict"],
            "bucket": r["bucket"],
            "adjudicationStatus": r["adjudication_status"],
            "labelGrade": r["label_grade"],
            "heardEventIds": heard,
            "payload": payload,
            "createdAtUtc": r["created_at_utc"],
        }

    def grade_and_treat_atomic(
        self,
        *,
        pair_id: str,
        pair_kind: str = "dpo",
        product: str = "",
        session_id: str = "",
        seq: int = 0,
        verdict: str,
        failure_mode: str = "",
        note: str = "",
        prompt_preview: str = "",
        promotion_text: str = "",
        decision3a_blocked: bool = False,
        data_class: str = "localOnly",
        actor: str = "owner",
        request_id: str = "",
        label_grade: str | None = None,
        heard_event_ids: list[str] | None = None,
        relations: list[dict[str, Any]] | None = None,
        allow_threat_override: bool = False,
        _test_fail_after_grade: bool = False,
    ) -> dict[str, Any]:
        """Update pair_grades + evidence_treatments and append revision/assessment/relations in ONE SQLite tx."""
        pid = pair_id.strip()
        if not pid:
            raise ValueError("pairId is required")
        if verdict not in PAIR_VERDICTS:
            raise ValueError(f"Invalid verdict: {verdict}. Expected one of {PAIR_VERDICTS}")
        if failure_mode not in FAILURE_MODES:
            raise ValueError(f"Invalid failureMode: {failure_mode}. Expected one of {FAILURE_MODES}")

        norm_kind = pair_kind if pair_kind in PAIR_KINDS else "dpo"
        bucket = "eval_or_omit" if verdict == "drop" else verdict
        adj_status = "rejected" if verdict == "drop" else "approved"
        grade_val = label_grade or ("excluded" if verdict == "drop" else "confirmed")
        if grade_val not in LABEL_GRADES:
            raise ValueError(f"Invalid labelGrade: {grade_val}. Expected one of {LABEL_GRADES}")
        norm_actor = (actor or "owner").strip() or "owner"
        norm_req = (request_id or "").strip()

        # Promotion-boundary threat scan strictly on durable memory / skill promotion (never raw local archives).
        threat_hits: list[dict[str, str]] = []
        if bucket in PROMOTION_GATED_BUCKETS and adj_status == "approved":
            scan_blob = "\n".join(x for x in (prompt_preview, note, promotion_text) if x)
            threat_hits = scan_promotion_threats(scan_blob)
            if threat_hits and not allow_threat_override:
                patterns = ", ".join(sorted({h["pattern"] for h in threat_hits}))
                return {
                    "ok": False,
                    "status": 422,
                    "code": "promotion_threat_blocked",
                    "threatHits": threat_hits,
                    "error": (
                        f"Blocked promotion into {bucket}: write-boundary threat scan flagged "
                        f"{patterns}. Keep raw traces local or scrub before promoting."
                    ),
                }

        source_event_id = pid.split(":", 1)[-1]
        heard_clean: list[str] = []
        for eid in (heard_event_ids or [source_event_id]):
            s = str(eid or "").strip()
            if s and s not in heard_clean:
                heard_clean.append(s)
        if source_event_id and source_event_id not in heard_clean:
            heard_clean.insert(0, source_event_id)

        now = _utc_now_iso()
        rationale = f"{failure_mode or 'graded'}{': ' + note if note else ''}"
        payload_doc = {
            "pairId": pid,
            "pairKind": norm_kind,
            "product": product,
            "sessionId": session_id,
            "seq": int(seq or 0),
            "verdict": verdict,
            "bucket": bucket,
            "adjudicationStatus": adj_status,
            "failureMode": failure_mode,
            "note": note[:1000],
            "decision3ABlocked": bool(decision3a_blocked),
            "dataClass": data_class,
        }

        with self._lock, contextlib.closing(self._connect(isolation_level=None)) as con:
            con.execute("BEGIN IMMEDIATE")
            try:
                if norm_req:
                    existing_rev = con.execute(
                        "SELECT * FROM judgment_revisions WHERE actor = ? AND request_id = ?",
                        (norm_actor, norm_req),
                    ).fetchone()
                    if existing_rev is not None:
                        existing_grade = con.execute(
                            "SELECT * FROM pair_grades WHERE pair_id = ?", (pid,)
                        ).fetchone()
                        existing_treat = con.execute(
                            "SELECT * FROM evidence_treatments WHERE item_id = ?", (pid,)
                        ).fetchone()
                        con.execute("COMMIT")
                        return {
                            "ok": True,
                            "idempotentReplay": True,
                            "grade": self._row_to_pair_grade(existing_grade) if existing_grade else None,
                            "treatment": self._row_to_treatment(existing_treat) if existing_treat else None,
                            "revision": self._row_to_revision(existing_rev),
                            "labelGrade": existing_rev["label_grade"],
                            "heardEventIds": json.loads(existing_rev["heard_event_ids_json"] or "[]"),
                        }

                con.execute(
                    """
                    INSERT INTO pair_grades (
                        pair_id, pair_kind, product, session_id, seq, verdict,
                        failure_mode, note, decision3a_blocked, data_class, updated_at_utc
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(pair_id) DO UPDATE SET
                        pair_kind = excluded.pair_kind,
                        verdict = excluded.verdict,
                        failure_mode = excluded.failure_mode,
                        note = excluded.note,
                        decision3a_blocked = excluded.decision3a_blocked,
                        data_class = excluded.data_class,
                        updated_at_utc = excluded.updated_at_utc
                    """,
                    (
                        pid,
                        norm_kind,
                        product,
                        session_id,
                        int(seq or 0),
                        verdict,
                        failure_mode,
                        note[:1000],
                        1 if decision3a_blocked else 0,
                        data_class,
                        now,
                    ),
                )
                if _test_fail_after_grade:
                    raise sqlite3.OperationalError("injected atomic rollback failure")

                con.execute(
                    """
                    INSERT INTO evidence_treatments (
                        item_id, source_event_id, product, prompt_preview, bucket,
                        adjudication_status, data_class, valid_until_utc, rationale,
                        decision3a_blocked, updated_at_utc
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(item_id) DO UPDATE SET
                        bucket = excluded.bucket,
                        adjudication_status = excluded.adjudication_status,
                        data_class = excluded.data_class,
                        valid_until_utc = excluded.valid_until_utc,
                        rationale = excluded.rationale,
                        decision3a_blocked = excluded.decision3a_blocked,
                        updated_at_utc = excluded.updated_at_utc
                    """,
                    (
                        pid,
                        source_event_id,
                        product,
                        prompt_preview[:240],
                        bucket,
                        adj_status,
                        data_class,
                        None,
                        rationale,
                        1 if decision3a_blocked else 0,
                        now,
                    ),
                )

                cur = con.execute(
                    """
                    INSERT INTO judgment_revisions (
                        entity_id, entity_kind, actor, request_id, verdict, bucket,
                        adjudication_status, label_grade, heard_event_ids_json, payload_json, created_at_utc
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        pid,
                        f"pair:{norm_kind}",
                        norm_actor,
                        norm_req,
                        verdict,
                        bucket,
                        adj_status,
                        grade_val,
                        json.dumps(heard_clean, ensure_ascii=False),
                        json.dumps(payload_doc, ensure_ascii=False),
                        now,
                    ),
                )
                rev_id = int(cur.lastrowid or 0)
                con.execute(
                    """
                    INSERT INTO judgment_assessments (
                        rev_id, entity_id, label_grade, failure_mode, note, threat_hits_json, created_at_utc
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        rev_id,
                        pid,
                        grade_val,
                        failure_mode,
                        note[:1000],
                        json.dumps(threat_hits, ensure_ascii=False),
                        now,
                    ),
                )
                rel_rows: list[tuple[str, str, str, dict[str, Any]]] = [
                    (pid, source_event_id, "evidence_for", {"pairKind": norm_kind})
                ]
                for rel in (relations or []):
                    dst = str(rel.get("dstId") or "").strip()
                    rkind = str(rel.get("relationKind") or "").strip()
                    if dst and rkind:
                        rel_rows.append((pid, dst, rkind, dict(rel.get("meta") or {})))
                for src_id, dst_id, rkind, meta_obj in rel_rows:
                    con.execute(
                        """
                        INSERT INTO judgment_relations (
                            rev_id, src_id, dst_id, relation_kind, meta_json, created_at_utc
                        ) VALUES (?, ?, ?, ?, ?, ?)
                        """,
                        (rev_id, src_id, dst_id, rkind, json.dumps(meta_obj, ensure_ascii=False), now),
                    )
                con.execute("COMMIT")
                grade_row = con.execute("SELECT * FROM pair_grades WHERE pair_id = ?", (pid,)).fetchone()
                treat_row = con.execute("SELECT * FROM evidence_treatments WHERE item_id = ?", (pid,)).fetchone()
                rev_row = con.execute("SELECT * FROM judgment_revisions WHERE rev_id = ?", (rev_id,)).fetchone()
            except Exception:
                with contextlib.suppress(Exception):
                    con.execute("ROLLBACK")
                raise

        return {
            "ok": True,
            "idempotentReplay": False,
            "grade": self._row_to_pair_grade(grade_row),
            "treatment": self._row_to_treatment(treat_row),
            "revision": self._row_to_revision(rev_row),
            "labelGrade": grade_val,
            "heardEventIds": heard_clean,
        }

    def adjudicate_treatment_atomic(
        self,
        *,
        item_id: str,
        source_event_id: str,
        bucket: str,
        adjudication_status: str = "approved",
        product: str = "",
        prompt_preview: str = "",
        promotion_text: str = "",
        data_class: str = "localOnly",
        valid_until_utc: str | None = None,
        rationale: str = "",
        decision3a_blocked: bool = False,
        actor: str = "owner",
        request_id: str = "",
        label_grade: str | None = None,
        heard_event_ids: list[str] | None = None,
        allow_threat_override: bool = False,
    ) -> dict[str, Any]:
        """Adjudicate an evidence item in ONE SQLite tx with append-only revision + promotion threat gate."""
        iid = item_id.strip()
        if not iid:
            raise ValueError("itemId is required")
        if bucket not in EVIDENCE_BUCKETS:
            raise ValueError(f"Invalid bucket: {bucket}. Expected one of {EVIDENCE_BUCKETS}")
        if adjudication_status not in ("pending", "approved", "rejected"):
            raise ValueError(f"Invalid adjudicationStatus: {adjudication_status}")
        grade_val = label_grade or (
            "excluded"
            if adjudication_status == "rejected"
            else ("confirmed" if adjudication_status == "approved" else "weak")
        )
        if grade_val not in LABEL_GRADES:
            raise ValueError(f"Invalid labelGrade: {grade_val}. Expected one of {LABEL_GRADES}")
        norm_actor = (actor or "owner").strip() or "owner"
        norm_req = (request_id or "").strip()

        threat_hits: list[dict[str, str]] = []
        if bucket in PROMOTION_GATED_BUCKETS and adjudication_status == "approved":
            scan_blob = "\n".join(x for x in (prompt_preview, rationale, promotion_text) if x)
            threat_hits = scan_promotion_threats(scan_blob)
            if threat_hits and not allow_threat_override:
                patterns = ", ".join(sorted({h["pattern"] for h in threat_hits}))
                return {
                    "ok": False,
                    "status": 422,
                    "code": "promotion_threat_blocked",
                    "threatHits": threat_hits,
                    "error": (
                        f"Blocked promotion into {bucket}: write-boundary threat scan flagged "
                        f"{patterns}. Keep raw traces local or scrub before promoting."
                    ),
                }

        src_eid = (source_event_id or iid).strip()
        heard_clean: list[str] = []
        for eid in (heard_event_ids or [src_eid]):
            s = str(eid or "").strip()
            if s and s not in heard_clean:
                heard_clean.append(s)
        if src_eid and src_eid not in heard_clean:
            heard_clean.insert(0, src_eid)

        now = _utc_now_iso()
        payload_doc = {
            "itemId": iid,
            "sourceEventId": src_eid,
            "bucket": bucket,
            "adjudicationStatus": adjudication_status,
            "product": product,
            "dataClass": data_class,
            "validUntilUtc": valid_until_utc,
            "rationale": rationale,
            "decision3ABlocked": bool(decision3a_blocked),
        }

        with self._lock, contextlib.closing(self._connect(isolation_level=None)) as con:
            con.execute("BEGIN IMMEDIATE")
            try:
                if norm_req:
                    existing_rev = con.execute(
                        "SELECT * FROM judgment_revisions WHERE actor = ? AND request_id = ?",
                        (norm_actor, norm_req),
                    ).fetchone()
                    if existing_rev is not None:
                        existing_treat = con.execute(
                            "SELECT * FROM evidence_treatments WHERE item_id = ?", (iid,)
                        ).fetchone()
                        con.execute("COMMIT")
                        return {
                            "ok": True,
                            "idempotentReplay": True,
                            "treatment": self._row_to_treatment(existing_treat) if existing_treat else None,
                            "revision": self._row_to_revision(existing_rev),
                            "labelGrade": existing_rev["label_grade"],
                            "heardEventIds": json.loads(existing_rev["heard_event_ids_json"] or "[]"),
                        }

                con.execute(
                    """
                    INSERT INTO evidence_treatments (
                        item_id, source_event_id, product, prompt_preview, bucket,
                        adjudication_status, data_class, valid_until_utc, rationale,
                        decision3a_blocked, updated_at_utc
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(item_id) DO UPDATE SET
                        bucket = excluded.bucket,
                        adjudication_status = excluded.adjudication_status,
                        data_class = excluded.data_class,
                        valid_until_utc = excluded.valid_until_utc,
                        rationale = excluded.rationale,
                        decision3a_blocked = excluded.decision3a_blocked,
                        updated_at_utc = excluded.updated_at_utc
                    """,
                    (
                        iid,
                        src_eid,
                        product,
                        prompt_preview[:240],
                        bucket,
                        adjudication_status,
                        data_class,
                        valid_until_utc,
                        rationale,
                        1 if decision3a_blocked else 0,
                        now,
                    ),
                )
                cur = con.execute(
                    """
                    INSERT INTO judgment_revisions (
                        entity_id, entity_kind, actor, request_id, verdict, bucket,
                        adjudication_status, label_grade, heard_event_ids_json, payload_json, created_at_utc
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        iid,
                        "treatment",
                        norm_actor,
                        norm_req,
                        bucket,
                        bucket,
                        adjudication_status,
                        grade_val,
                        json.dumps(heard_clean, ensure_ascii=False),
                        json.dumps(payload_doc, ensure_ascii=False),
                        now,
                    ),
                )
                rev_id = int(cur.lastrowid or 0)
                con.execute(
                    """
                    INSERT INTO judgment_assessments (
                        rev_id, entity_id, label_grade, failure_mode, note, threat_hits_json, created_at_utc
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        rev_id,
                        iid,
                        grade_val,
                        "",
                        rationale[:1000],
                        json.dumps(threat_hits, ensure_ascii=False),
                        now,
                    ),
                )
                con.execute(
                    """
                    INSERT INTO judgment_relations (
                        rev_id, src_id, dst_id, relation_kind, meta_json, created_at_utc
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        rev_id,
                        iid,
                        src_eid,
                        "evidence_for",
                        json.dumps({"bucket": bucket}, ensure_ascii=False),
                        now,
                    ),
                )
                con.execute("COMMIT")
                treat_row = con.execute("SELECT * FROM evidence_treatments WHERE item_id = ?", (iid,)).fetchone()
                rev_row = con.execute("SELECT * FROM judgment_revisions WHERE rev_id = ?", (rev_id,)).fetchone()
            except Exception:
                with contextlib.suppress(Exception):
                    con.execute("ROLLBACK")
                raise

        return {
            "ok": True,
            "idempotentReplay": False,
            "treatment": self._row_to_treatment(treat_row),
            "revision": self._row_to_revision(rev_row),
            "labelGrade": grade_val,
            "heardEventIds": heard_clean,
        }

    def list_judgment_revisions(
        self,
        *,
        entity_id: str | None = None,
        limit: int = 50,
    ) -> dict[str, Any]:
        lim = max(1, min(200, int(limit)))
        with self._lock, contextlib.closing(self._connect()) as con:
            if entity_id:
                rows = con.execute(
                    "SELECT * FROM judgment_revisions WHERE entity_id = ? ORDER BY rev_id DESC LIMIT ?",
                    (entity_id, lim),
                ).fetchall()
                total = int(
                    con.execute(
                        "SELECT count(*) FROM judgment_revisions WHERE entity_id = ?", (entity_id,)
                    ).fetchone()[0]
                )
            else:
                rows = con.execute(
                    "SELECT * FROM judgment_revisions ORDER BY rev_id DESC LIMIT ?",
                    (lim,),
                ).fetchall()
                total = int(con.execute("SELECT count(*) FROM judgment_revisions").fetchone()[0])
            assessment_count = int(con.execute("SELECT count(*) FROM judgment_assessments").fetchone()[0])
            relation_count = int(con.execute("SELECT count(*) FROM judgment_relations").fetchone()[0])
        return {
            "items": [self._row_to_revision(r) for r in rows],
            "totalRevisions": total,
            "totalAssessments": assessment_count,
            "totalRelations": relation_count,
        }

    def record_checkpoint_replay(self, run_record: dict[str, Any]) -> dict[str, Any]:
        now = str(run_record.get("createdAtUtc") or _utc_now_iso())
        rid = str(run_record.get("replayRunId") or "")
        if not rid:
            raise ValueError("replayRunId is required")
        with self._lock, contextlib.closing(self._connect()) as con:
            con.execute(
                """
                INSERT INTO checkpoint_replay_runs (
                    replay_run_id, checkpoint_id, endpoint_url, model_name, source_kind,
                    truncate_disabled, shift_disabled, cases_total, cases_ok, cases_overflow,
                    cases_error, house_style_pass_rate, agreement_rate,
                    prompt_sha256_list_json, results_json, created_at_utc
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(replay_run_id) DO UPDATE SET
                    cases_total = excluded.cases_total,
                    cases_ok = excluded.cases_ok,
                    cases_overflow = excluded.cases_overflow,
                    cases_error = excluded.cases_error,
                    house_style_pass_rate = excluded.house_style_pass_rate,
                    agreement_rate = excluded.agreement_rate,
                    prompt_sha256_list_json = excluded.prompt_sha256_list_json,
                    results_json = excluded.results_json
                """,
                (
                    rid,
                    str(run_record.get("checkpointId") or ""),
                    str(run_record.get("endpointUrl") or ""),
                    str(run_record.get("modelName") or ""),
                    str(run_record.get("sourceKind") or "decision_capture"),
                    1 if run_record.get("truncateDisabled", True) else 0,
                    1 if run_record.get("shiftDisabled", True) else 0,
                    int(run_record.get("casesTotal") or 0),
                    int(run_record.get("casesOk") or 0),
                    int(run_record.get("casesOverflow") or 0),
                    int(run_record.get("casesError") or 0),
                    run_record.get("houseStylePassRate"),
                    run_record.get("agreementRate"),
                    json.dumps(run_record.get("promptSha256List") or [], ensure_ascii=False),
                    json.dumps(run_record.get("results") or [], ensure_ascii=False),
                    now,
                ),
            )
            con.commit()
        return run_record

    def list_checkpoint_replays(self, limit: int = 20) -> list[dict[str, Any]]:
        lim = max(1, min(100, int(limit)))
        with self._lock, contextlib.closing(self._connect()) as con:
            rows = con.execute(
                "SELECT * FROM checkpoint_replay_runs ORDER BY created_at_utc DESC LIMIT ?",
                (lim,),
            ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            try:
                sha_list = json.loads(r["prompt_sha256_list_json"] or "[]")
            except Exception:
                sha_list = []
            try:
                results = json.loads(r["results_json"] or "[]")
            except Exception:
                results = []
            out.append(
                {
                    "replayRunId": r["replay_run_id"],
                    "checkpointId": r["checkpoint_id"],
                    "endpointUrl": r["endpoint_url"],
                    "modelName": r["model_name"],
                    "sourceKind": r["source_kind"],
                    "truncateDisabled": bool(r["truncate_disabled"]),
                    "shiftDisabled": bool(r["shift_disabled"]),
                    "casesTotal": int(r["cases_total"]),
                    "casesOk": int(r["cases_ok"]),
                    "casesOverflow": int(r["cases_overflow"]),
                    "casesError": int(r["cases_error"]),
                    "houseStylePassRate": r["house_style_pass_rate"],
                    "agreementRate": r["agreement_rate"],
                    "promptSha256List": sha_list,
                    "results": results,
                    "createdAtUtc": r["created_at_utc"],
                }
            )
        return out

    def record_lineage(
        self,
        *,
        source_event_id: str,
        example_id: str = "",
        dataset_version: str = "",
        training_job_id: str = "",
        release_id: str = "",
    ) -> dict[str, Any]:
        now = _utc_now_iso()
        with self._lock, contextlib.closing(self._connect()) as con:
            cur = con.execute(
                """
                INSERT INTO deletion_lineage (
                    source_event_id, example_id, dataset_version, training_job_id, release_id, created_at_utc
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (source_event_id, example_id, dataset_version, training_job_id, release_id, now),
            )
            con.commit()
            lid = int(cur.lastrowid or 0)
        return {
            "lineageId": lid,
            "sourceEventId": source_event_id,
            "exampleId": example_id,
            "datasetVersion": dataset_version,
            "trainingJobId": training_job_id,
            "releaseId": release_id,
            "createdAtUtc": now,
        }

    def check_deletion_impact(self, source_event_id: str) -> dict[str, Any]:
        """Trace deletion lineage and emit an explicit weight-unlearning warning if already trained."""
        with self._lock, contextlib.closing(self._connect()) as con:
            rows = con.execute(
                "SELECT * FROM deletion_lineage WHERE source_event_id = ? ORDER BY lineage_id ASC",
                (source_event_id,),
            ).fetchall()
        datasets = sorted({r["dataset_version"] for r in rows if r["dataset_version"]})
        jobs = sorted({r["training_job_id"] for r in rows if r["training_job_id"]})
        releases = sorted({r["release_id"] for r in rows if r["release_id"]})
        baked_into_weights = bool(jobs or releases)
        return {
            "sourceEventId": source_event_id,
            "lineageCount": len(rows),
            "datasets": datasets,
            "trainingJobs": jobs,
            "releases": releases,
            "bakedIntoWeights": baked_into_weights,
            "warning": (
                f"Source {source_event_id} already entered {len(jobs)} training job(s) and {len(releases)} release(s). "
                "Deleting raw text removes future access, while removing it from existing weights requires retraining from a pre-inclusion checkpoint."
                if baked_into_weights
                else None
            ),
        }

    def register_version(
        self,
        *,
        version_id: str,
        label: str,
        checkpoint_kind: str,
        base_model: str,
        adapter_path: str = "",
        memory_baseline_pass: float | None = None,
        candidate_pass: float | None = None,
        retention_gsm8k: float | None = None,
        eval_passed: bool = False,
        tombstone_clean: bool = True,
        parent_version_id: str | None = None,
        lineage_dataset: str = "",
        notes: str = "",
    ) -> dict[str, Any]:
        if checkpoint_kind not in CHECKPOINT_KINDS:
            raise ValueError(f"Invalid checkpointKind: {checkpoint_kind}")
        now = _utc_now_iso()
        with self._lock, contextlib.closing(self._connect()) as con:
            existing = con.execute("SELECT status, created_at_utc FROM agent_versions WHERE version_id = ?", (version_id,)).fetchone()
            status = str(existing["status"]) if existing else "candidate"
            created = str(existing["created_at_utc"]) if existing else now
            con.execute(
                """
                INSERT INTO agent_versions (
                    version_id, label, checkpoint_kind, base_model, adapter_path,
                    memory_baseline_pass, candidate_pass, retention_gsm8k,
                    eval_passed, tombstone_clean, status, parent_version_id,
                    lineage_dataset, notes, created_at_utc, updated_at_utc
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(version_id) DO UPDATE SET
                    label = excluded.label,
                    checkpoint_kind = excluded.checkpoint_kind,
                    base_model = excluded.base_model,
                    adapter_path = excluded.adapter_path,
                    memory_baseline_pass = excluded.memory_baseline_pass,
                    candidate_pass = excluded.candidate_pass,
                    retention_gsm8k = excluded.retention_gsm8k,
                    eval_passed = excluded.eval_passed,
                    tombstone_clean = excluded.tombstone_clean,
                    parent_version_id = excluded.parent_version_id,
                    lineage_dataset = excluded.lineage_dataset,
                    notes = excluded.notes,
                    updated_at_utc = excluded.updated_at_utc
                """,
                (
                    version_id,
                    label,
                    checkpoint_kind,
                    base_model,
                    adapter_path,
                    memory_baseline_pass,
                    candidate_pass,
                    retention_gsm8k,
                    1 if eval_passed else 0,
                    1 if tombstone_clean else 0,
                    status,
                    parent_version_id,
                    lineage_dataset,
                    notes,
                    created,
                    now,
                ),
            )
            con.commit()
            row = con.execute("SELECT * FROM agent_versions WHERE version_id = ?", (version_id,)).fetchone()
        return self._row_to_version(row)

    @staticmethod
    def _row_to_version(r: sqlite3.Row) -> dict[str, Any]:
        return {
            "versionId": r["version_id"],
            "label": r["label"],
            "checkpointKind": r["checkpoint_kind"],
            "baseModel": r["base_model"],
            "adapterPath": r["adapter_path"],
            "memoryBaselinePass": r["memory_baseline_pass"],
            "candidatePass": r["candidate_pass"],
            "retentionGsm8k": r["retention_gsm8k"],
            "evalPassed": bool(r["eval_passed"]),
            "tombstoneClean": bool(r["tombstone_clean"]),
            "status": r["status"],
            "parentVersionId": r["parent_version_id"],
            "lineageDataset": r["lineage_dataset"],
            "notes": r["notes"],
            "createdAtUtc": r["created_at_utc"],
            "updatedAtUtc": r["updated_at_utc"],
        }

    def list_versions(self) -> list[dict[str, Any]]:
        with self._lock, contextlib.closing(self._connect()) as con:
            rows = con.execute(
                "SELECT * FROM agent_versions ORDER BY CASE WHEN status='active' THEN 0 ELSE 1 END, updated_at_utc DESC"
            ).fetchall()
        return [self._row_to_version(r) for r in rows]

    def get_active_release(self) -> dict[str, Any] | None:
        if not self.active_release_path.is_file():
            return None
        try:
            return json.loads(self.active_release_path.read_text(encoding="utf-8"))
        except Exception:
            return None

    def _write_release_pointer(self, pointer: dict[str, Any]) -> None:
        tmp = self.active_release_path.parent / f".{self.active_release_path.name}.tmp"
        tmp.write_text(json.dumps(pointer, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, self.active_release_path)

    def promote_version(self, version_id: str) -> dict[str, Any]:
        """Promote a candidate version atomically after enforcing CanaryGate checks."""
        with self._lock, contextlib.closing(self._connect()) as con:
            row = con.execute("SELECT * FROM agent_versions WHERE version_id = ?", (version_id,)).fetchone()
            if row is None:
                return {"ok": False, "status": 404, "error": f"Unknown versionId: {version_id}"}
            ver = self._row_to_version(row)

            # Enforce CanaryGate
            reasons: list[str] = []
            if not ver["evalPassed"]:
                reasons.append("Held-out evaluation gate has not passed.")
            if not ver["tombstoneClean"]:
                reasons.append("Tombstone / deletion check is not clean.")
            if ver["retentionGsm8k"] is not None and float(ver["retentionGsm8k"]) < 0.90:
                reasons.append(f"GSM8K retention {ver['retentionGsm8k']:.2f} is below 0.90 threshold.")
            if (
                ver["memoryBaselinePass"] is not None
                and ver["candidatePass"] is not None
                and float(ver["candidatePass"]) < float(ver["memoryBaselinePass"])
            ):
                reasons.append(
                    f"Candidate pass rate ({ver['candidatePass']:.2%}) did not match or beat memory-only baseline ({ver['memoryBaselinePass']:.2%})."
                )
            if reasons:
                return {
                    "ok": False,
                    "status": 409,
                    "code": "canary_gate_blocked",
                    "error": " ".join(reasons),
                    "reasons": reasons,
                }

            prev_row = con.execute("SELECT version_id FROM agent_versions WHERE status = 'active'").fetchone()
            prev_active_id = str(prev_row["version_id"]) if prev_row and prev_row["version_id"] != version_id else None
            now = _utc_now_iso()
            if prev_active_id:
                con.execute(
                    "UPDATE agent_versions SET status = 'archived', updated_at_utc = ? WHERE version_id = ?",
                    (now, prev_active_id),
                )
            con.execute(
                "UPDATE agent_versions SET status = 'active', updated_at_utc = ? WHERE version_id = ?",
                (now, version_id),
            )
            con.commit()
            updated = self._row_to_version(
                con.execute("SELECT * FROM agent_versions WHERE version_id = ?", (version_id,)).fetchone()
            )

        pointer = {
            "activeVersionId": updated["versionId"],
            "previousVersionId": prev_active_id,
            "label": updated["label"],
            "baseModel": updated["baseModel"],
            "adapterPath": updated["adapterPath"],
            "promotedAtUtc": now,
            "memoryPreserved": True,
            "permissionsPreserved": True,
        }
        self._write_release_pointer(pointer)
        return {"ok": True, "version": updated, "pointer": pointer}

    def rollback_version(self) -> dict[str, Any]:
        """Atomically roll back activeAgentRelease.json to previousVersionId while preserving memory & permissions."""
        cur = self.get_active_release()
        if not cur or not cur.get("previousVersionId"):
            return {"ok": False, "status": 409, "error": "No previous active release recorded for rollback."}
        prev_id = str(cur["previousVersionId"])
        cur_id = str(cur.get("activeVersionId") or "")
        now = _utc_now_iso()
        with self._lock, contextlib.closing(self._connect()) as con:
            prev_row = con.execute("SELECT * FROM agent_versions WHERE version_id = ?", (prev_id,)).fetchone()
            if prev_row is None:
                return {"ok": False, "status": 404, "error": f"Previous version missing from registry: {prev_id}"}
            if cur_id:
                con.execute(
                    "UPDATE agent_versions SET status = 'rolled_back', updated_at_utc = ? WHERE version_id = ?",
                    (now, cur_id),
                )
            con.execute(
                "UPDATE agent_versions SET status = 'active', updated_at_utc = ? WHERE version_id = ?",
                (now, prev_id),
            )
            con.commit()
            restored = self._row_to_version(
                con.execute("SELECT * FROM agent_versions WHERE version_id = ?", (prev_id,)).fetchone()
            )

        pointer = {
            "activeVersionId": restored["versionId"],
            "previousVersionId": cur_id or None,
            "label": restored["label"],
            "baseModel": restored["baseModel"],
            "adapterPath": restored["adapterPath"],
            "promotedAtUtc": now,
            "rolledBackFrom": cur_id,
            "memoryPreserved": True,
            "permissionsPreserved": True,
        }
        self._write_release_pointer(pointer)
        return {"ok": True, "version": restored, "pointer": pointer}


class StudioService:
    """Phase 5 Post-Training Studio orchestrator combining real local assets with StudioStore."""

    def __init__(
        self,
        *,
        corpus_engine: Any = None,
        store: StudioStore | None = None,
        benchmark_dir: Path = DEFAULT_BENCHMARK_DIR,
        models_dir: Path = DEFAULT_MODELS_DIR,
        hf_cache_dir: Path = DEFAULT_HF_CACHE_DIR,
        covenant_dir: Path = DEFAULT_COVENANT_DIR,
        house_style_dir: Path = DEFAULT_HOUSE_STYLE_DIR,
        manifest_dir: Path = DEFAULT_MANIFEST_DIR,
        gpu_lock_path: Path = DEFAULT_GPU_LOCK_PATH,
        boards_root: Path = DEFAULT_BOARDS_ROOT,
    ) -> None:
        self.corpus_engine = corpus_engine
        self.store = store or StudioStore()
        self.benchmark_dir = Path(benchmark_dir)
        self.models_dir = Path(models_dir)
        self.hf_cache_dir = Path(hf_cache_dir)
        self.covenant_dir = Path(covenant_dir)
        self.house_style_dir = Path(house_style_dir)
        self.manifest_dir = Path(manifest_dir)
        self.gpu_lock_path = Path(gpu_lock_path)
        self.boards_root = Path(boards_root)

        self._lock = threading.Lock()
        self._bm25: evalBenchmark.TrainOnlyBM25 | None = None
        self._holdout_cache: list[dict[str, Any]] | None = None
        self._cloud_audit_cache: tuple[float, dict[str, Any]] | None = None
        self._reasoning_supply_cache: tuple[float, dict[str, Any]] | None = None
        self._seed_default_versions()

    def _seed_default_versions(self) -> None:
        """Seed real discovered local baselines/checkpoints into agent_versions on first run (idempotent)."""
        if self.store.list_versions():
            return
        # 1. Seed Base + Memory-Only baseline from real benchmarkV1 eval runs
        runs = self._scan_eval_runs()
        qwen4_run = next((r for r in runs if "Qwen4-35B" in r["model"]), None)
        ref_run = next((r for r in runs if r["backend"] == "reference"), None)
        base_pass = (
            qwen4_run["passRates"].get("houseStyleAllPass")
            if qwen4_run
            else (ref_run["passRates"].get("houseStyleAllPass") if ref_run else 0.75)
        )
        self.store.register_version(
            version_id="base-qwen4-35b-memory-only",
            label="Qwen4-35B-A3B · Memory-Only Baseline (BM25)",
            checkpoint_kind="serving_artifact",
            base_model="Qwen4-35B-A3B-abliterated-MLX-43GB",
            adapter_path="",
            memory_baseline_pass=base_pass,
            candidate_pass=base_pass,
            retention_gsm8k=1.0,
            eval_passed=True,
            tombstone_clean=True,
            lineage_dataset="benchmarkV1/eval/retrievalTrainCorpus.jsonl",
            notes="Baseline local model with train-only BM25 memory retrieval and zero weight edits.",
        )
        self.store.promote_version("base-qwen4-35b-memory-only")

        # 2. Seed real covenantClose RL checkpoint if present on disk
        covenant_runs = self._scan_covenant_checkpoints()
        for ck in covenant_runs[:3]:
            gsm = ck.get("gsm8kAccuracy")
            self.store.register_version(
                version_id=f"covenant-{ck['runId']}",
                label=f"{ck['runId']} ({ck['model']})",
                checkpoint_kind="training_checkpoint",
                base_model=ck["model"],
                adapter_path=ck["weightsPath"],
                memory_baseline_pass=0.65,
                candidate_pass=ck.get("lastBenchmarkPass"),
                retention_gsm8k=gsm,
                eval_passed=bool(gsm is not None and gsm >= 0.90),
                tombstone_clean=True,
                parent_version_id="base-qwen4-35b-memory-only",
                lineage_dataset="covenantClose/packs/covenant-stepdown-pair",
                notes=f"Real local MLX RLVR adapter ({ck['format']}); bridgeable via normalize_adapter_for_mlx_lm().",
            )

    @staticmethod
    def _classify_local_model_role(name: str) -> tuple[str, str]:
        low = (name or "").lower()
        if any(tok in low for tok in ("whisper", "parakeet", "diarization", "tts", "voicechat")):
            return "audio_ocr_utility", "Audio / Speech"
        if any(tok in low for tok in ("docling", "ocr", "embed", "rerank")):
            return "audio_ocr_utility", "Document / Utility"
        if "chat-template" in low or "fixed-chat-templates" in low:
            return "audio_ocr_utility", "Template Asset"
        return "llm_trainable", "Trainable LLM"

    def _scan_local_models(self) -> list[dict[str, Any]]:
        models: list[dict[str, Any]] = []
        if self.models_dir.is_dir():
            for p in sorted(self.models_dir.iterdir()):
                if p.is_dir() and not p.name.startswith("."):
                    role, role_label = self._classify_local_model_role(p.name)
                    models.append(
                        {
                            "name": p.name,
                            "source": "local_models",
                            "path": str(p),
                            "mlxReady": True,
                            "modelRole": role,
                            "roleLabel": role_label,
                        }
                    )
        if self.hf_cache_dir.is_dir():
            for p in sorted(self.hf_cache_dir.glob("models--*")):
                name = p.name.replace("models--", "", 1).replace("--", "/")
                if any(tok in name.lower() for tok in ("mlx", "qwen", "gemma", "inkling", "fin-o1")):
                    role, role_label = self._classify_local_model_role(name)
                    models.append(
                        {
                            "name": name,
                            "source": "hf_cache",
                            "path": str(p),
                            "mlxReady": "mlx" in name.lower() or "4bit" in name.lower() or "8bit" in name.lower(),
                            "modelRole": role,
                            "roleLabel": role_label,
                        }
                    )
        models.sort(key=lambda m: (0 if m["modelRole"] == "llm_trainable" else 1, 0 if m["mlxReady"] else 1, m["name"].lower()))
        return models[:24]

    def _scan_reasoning_supply(self) -> dict[str, Any]:
        """Query live plaintext reasoning supply and dual-tool correction episodes from corpus.duckdb (cached 180s)."""
        now_m = time.monotonic()
        with self._lock:
            if self._reasoning_supply_cache and (now_m - self._reasoning_supply_cache[0]) < 180.0:
                return self._reasoning_supply_cache[1]

        empty: dict[str, Any] = {
            "available": False,
            "totalThinkingEvents": 0,
            "totalLongPlaintext": 0,
            "totalOpaqueOnly": 0,
            "dualToolCorrections": 0,
            "byFamily": [],
        }

        own_con = None
        cur = None
        try:
            if self.corpus_engine is not None and hasattr(self.corpus_engine, "cursor"):
                cur = self.corpus_engine.cursor()
            elif self.benchmark_dir == DEFAULT_BENCHMARK_DIR and DEFAULT_CORPUS_DB.is_file():
                import duckdb

                own_con = duckdb.connect(str(DEFAULT_CORPUS_DB), read_only=True)
                cur = own_con.cursor()
            else:
                return empty

            rows = cur.execute(
                """
                SELECT
                  CASE
                    WHEN product IN ('claudeCode', 'claudePassthrough', 'claudeAi', 'cowork', 'claudeDesign', 'claudeCodeCloud') THEN 'claude'
                    WHEN product IN ('antigravity', 'gemini', 'geminiCli') THEN 'gemini'
                    WHEN product IN ('codex', 'codexPassthrough', 'chatgpt', 'openai', 'codexHistory') THEN 'codex'
                    WHEN product = 'hermes' THEN 'hermes'
                    ELSE 'other'
                  END AS family,
                  count(*) AS total_thinking,
                  count(*) FILTER (WHERE length(coalesce(text, '')) >= 200) AS long_plaintext,
                  count(*) FILTER (WHERE coalesce(text, '') = '' AND content_json IS NOT NULL) AS opaque_only
                FROM events
                WHERE kind = 'thinking'
                GROUP BY 1
                ORDER BY 3 DESC
                """
            ).fetchall()

            hm_cols = {str(r[1]) for r in cur.execute("PRAGMA table_info('human_messages')").fetchall()}
            dual_tools = 0
            if "context_before" in hm_cols:
                dual_tools = int(
                    cur.execute(
                        """
                        SELECT count(*) FROM human_messages
                        WHERE is_canonical = TRUE
                          AND has_secret = FALSE
                          AND context_has_secret = FALSE
                          AND turn_index >= 2
                          AND length(coalesce(prev_assistant_text, '')) >= 40
                          AND length(coalesce(reply_final_text, next_assistant_text, '')) >= 40
                          AND length(coalesce(text_typed, '')) BETWEEN 12 AND 800
                          AND regexp_matches(lower(text_typed), ?)
                          AND tool_calls_after > 0
                          AND coalesce(len(list_filter(context_before, lambda x: x.kind = 'tool_call')), 0) > 0
                        """,
                        [CORRECTION_PUSHBACK_SQL_REGEX],
                    ).fetchone()[0]
                    or 0
                )

            by_family: list[dict[str, Any]] = []
            tot_events = 0
            tot_long = 0
            tot_opaque = 0
            for fam, tot, long_ct, opaque_ct in rows:
                t_i = int(tot or 0)
                l_i = int(long_ct or 0)
                o_i = int(opaque_ct or 0)
                tot_events += t_i
                tot_long += l_i
                tot_opaque += o_i
                by_family.append(
                    {
                        "family": str(fam),
                        "totalThinking": t_i,
                        "longPlaintext": l_i,
                        "opaqueOnly": o_i,
                    }
                )
            res = {
                "available": True,
                "totalThinkingEvents": tot_events,
                "totalLongPlaintext": tot_long,
                "totalOpaqueOnly": tot_opaque,
                "dualToolCorrections": dual_tools,
                "byFamily": by_family,
            }
            with self._lock:
                self._reasoning_supply_cache = (time.monotonic(), res)
            return res
        except Exception:
            return empty
        finally:
            if own_con is not None:
                own_con.close()

    def _scan_eval_runs(self) -> list[dict[str, Any]]:
        runs_dir = self.benchmark_dir / "eval" / "runs"
        if not runs_dir.is_dir():
            return []
        out: list[dict[str, Any]] = []
        for fpath in sorted(runs_dir.glob("*.json"), reverse=True)[:16]:
            try:
                doc = json.loads(fpath.read_text(encoding="utf-8", errors="replace"))
            except (OSError, json.JSONDecodeError):
                continue
            summ = doc.get("summary")
            if not isinstance(summ, dict):
                continue
            out.append(
                {
                    "runFile": fpath.name,
                    "evaluatedAtUtc": summ.get("evaluatedAtUtc"),
                    "backend": summ.get("backend") or "unknown",
                    "model": summ.get("model") or "unknown",
                    "adapterPath": summ.get("adapterPath"),
                    "retrieval": summ.get("retrieval") or "none",
                    "cloudSafeOnly": bool(summ.get("cloudSafeOnly")),
                    "evaluatedCount": int(summ.get("evaluatedCount") or 0),
                    "avgLatencySec": summ.get("avgLatencySec"),
                    "passRates": summ.get("passRates") or {},
                }
            )
        return out

    def _scan_covenant_checkpoints(self) -> list[dict[str, Any]]:
        runs_dir = self.covenant_dir / "runs"
        if not runs_dir.is_dir():
            return []
        # Map GSM8K retention JSONs if present
        gsm_by_adapter: dict[str, dict[str, Any]] = {}
        for jf in runs_dir.glob("gsm8k*.json"):
            try:
                doc = json.loads(jf.read_text(encoding="utf-8", errors="replace"))
                adp = str(doc.get("adapter") or "")
                if adp:
                    gsm_by_adapter[Path(adp).parent.name] = {
                        "file": jf.name,
                        "accuracy": doc.get("accuracy"),
                        "correct": doc.get("correct"),
                        "count": doc.get("count"),
                    }
            except Exception:
                continue

        checkpoints: list[dict[str, Any]] = []
        for rdir in sorted(runs_dir.iterdir(), reverse=True):
            if not rdir.is_dir() or rdir.name.startswith("."):
                continue
            weights = rdir / "adapters_final.safetensors"
            mlx_weights = rdir / "adapters.safetensors"
            wfile = weights if weights.is_file() else (mlx_weights if mlx_weights.is_file() else None)
            if wfile is None:
                continue
            cfg: dict[str, Any] = {}
            cfg_path = rdir / "config.json"
            if cfg_path.is_file():
                try:
                    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
                except Exception:
                    cfg = {}
            metrics: list[dict[str, Any]] = []
            mpath = rdir / "metrics.jsonl"
            if mpath.is_file():
                for line in mpath.read_text(encoding="utf-8", errors="replace").splitlines():
                    if line.strip():
                        try:
                            metrics.append(json.loads(line))
                        except json.JSONDecodeError:
                            continue
            last_m = metrics[-1] if metrics else {}
            peak_gb = max((float(m.get("peak_mem_gb") or 0.0) for m in metrics), default=None)
            gsm = gsm_by_adapter.get(rdir.name)
            fmt = "mlx_lm_native" if (rdir / "adapter_config.json").is_file() and mlx_weights.is_file() else "covenant_safetensors"
            checkpoints.append(
                {
                    "runId": rdir.name,
                    "runDir": str(rdir),
                    "weightsPath": str(wfile),
                    "weightsBytes": wfile.stat().st_size,
                    "format": fmt,
                    "needsMlxLmBridge": fmt != "mlx_lm_native",
                    "model": str(cfg.get("model") or "unknown"),
                    "loraRank": cfg.get("lora_rank"),
                    "trainableParams": cfg.get("trainable_params"),
                    "rewardMode": cfg.get("reward_mode"),
                    "steps": len(metrics) or int(cfg.get("steps") or 0),
                    "lastMeanReward": last_m.get("mean_reward"),
                    "lastBenchmarkPass": last_m.get("mean_benchmark_pass"),
                    "peakMemGb": round(peak_gb, 2) if peak_gb else None,
                    "gsm8kAccuracy": gsm.get("accuracy") if gsm else None,
                    "metrics": [
                        {
                            "step": m.get("step"),
                            "meanReward": m.get("mean_reward"),
                            "meanBenchmarkPass": m.get("mean_benchmark_pass"),
                            "loss": m.get("loss"),
                            "kl": m.get("kl"),
                            "peakMemGb": m.get("peak_mem_gb"),
                        }
                        for m in metrics[-20:]
                    ],
                }
            )
        return checkpoints

    def _scan_verifier_packs(self) -> list[dict[str, Any]]:
        packs: list[dict[str, Any]] = []
        if self.house_style_dir.is_dir():
            packs.append(
                {
                    "id": "houseStyleTask",
                    "name": "House Style Verifier",
                    "category": "Writing & Voice",
                    "path": str(self.house_style_dir),
                    "verifierType": "deterministic_python",
                    "checks": ["noEmDash", "noBannedWords", "listsAtMostFive", "noAssistantWord"],
                    "cliCommand": "cd ~/projects/active/corpus-warehouse/v2 && uv run python benchmark/evalBenchmark.py --backend reference --limit 50",
                    "available": True,
                }
            )
        cov_pack = self.covenant_dir / "packs" / "covenant-stepdown-pair"
        if cov_pack.is_dir():
            packs.append(
                {
                    "id": "covenant-stepdown-pair",
                    "name": "Covenant Step-Down Pair",
                    "category": "Finance & Verifiable RLVR",
                    "path": str(cov_pack),
                    "verifierType": "harbor_milestones",
                    "checks": ["R2_gated_milestone", "gsm8k_retention", "pack_auditor"],
                    "cliCommand": "cd ~/projects/active/covenantClose && uv run pytest",
                    "available": True,
                }
            )
        holdout = self.benchmark_dir / "eval" / "holdoutSample.jsonl"
        if holdout.is_file():
            packs.append(
                {
                    "id": "benchmarkV1-holdout",
                    "name": "Personal Chronological Holdout (120)",
                    "category": "Personal Judgment",
                    "path": str(holdout),
                    "verifierType": "chronological_split_bm25",
                    "checks": ["zero_group_leakage", "decision_3a", "houseStyleAllPass"],
                    "cliCommand": "cd ~/projects/active/corpus-warehouse/v2 && uv run python benchmark/evalBenchmark.py --backend mlx --retrieval bm25 --limit 30",
                    "available": True,
                }
            )
        return packs

    def _audit_cloud_safe_export(self, max_scan: int = 1500) -> dict[str, Any]:
        """Run Filter v5 + PII check across real benchmarkV1/cloudSafe/*.jsonl (cached 120s)."""
        now_m = time.monotonic()
        with self._lock:
            if self._cloud_audit_cache and (now_m - self._cloud_audit_cache[0]) < 120.0:
                return self._cloud_audit_cache[1]

        cs_dir = self.benchmark_dir / "cloudSafe"
        if not cs_dir.is_dir():
            return {"available": False, "scannedRows": 0, "secretHitRows": 0, "piiHitRows": 0, "ruleCounts": {}}

        scanned = 0
        secret_rows = 0
        pii_rows = 0
        rule_counts: collections.Counter[str] = collections.Counter()
        for split in ("test.jsonl", "valid.jsonl", "train.jsonl"):
            fp = cs_dir / split
            if not fp.is_file():
                continue
            with fp.open("r", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    if scanned >= max_scan:
                        break
                    if not line.strip():
                        continue
                    try:
                        rec = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    msgs = rec.get("messages") or []
                    if not isinstance(msgs, list):
                        continue
                    scanned += 1
                    res = screen_and_scrub_cloud_safe(msgs, scrub=False)
                    if res["secretHits"]:
                        secret_rows += 1
                        for h in res["secretHits"]:
                            rule_counts[f"secret:{h}"] += 1
                    if res["piiHits"]:
                        pii_rows += 1
                        for h in res["piiHits"]:
                            rule_counts[f"pii:{h}"] += 1
            if scanned >= max_scan:
                break

        result = {
            "available": True,
            "scannedRows": scanned,
            "secretHitRows": secret_rows,
            "piiHitRows": pii_rows,
            "cleanRows": max(0, scanned - len(set()) - max(secret_rows, pii_rows)),
            "cleanPct": round(((scanned - secret_rows - pii_rows) / scanned) * 100.0, 1) if scanned else 100.0,
            "topRules": [{"rule": k, "count": v} for k, v in rule_counts.most_common(8)],
        }
        with self._lock:
            self._cloud_audit_cache = (time.monotonic(), result)
        return result

    def _load_holdout_sample(self) -> list[dict[str, Any]]:
        if self._holdout_cache is not None:
            return self._holdout_cache
        hp = self.benchmark_dir / "eval" / "holdoutSample.jsonl"
        rows: list[dict[str, Any]] = []
        if hp.is_file():
            for line in hp.read_text(encoding="utf-8", errors="replace").splitlines():
                if not line.strip():
                    continue
                try:
                    rows.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
        self._holdout_cache = rows
        return rows

    def _get_bm25(self) -> evalBenchmark.TrainOnlyBM25 | None:
        with self._lock:
            if self._bm25 is not None:
                return self._bm25
        rp = self.benchmark_dir / "eval" / "retrievalTrainCorpus.jsonl"
        if not rp.is_file():
            return None
        docs: list[dict[str, Any]] = []
        with rp.open("r", encoding="utf-8", errors="replace") as fh:
            for idx, line in enumerate(fh):
                if idx >= 4000:
                    break
                if line.strip():
                    try:
                        docs.append(json.loads(line))
                    except json.JSONDecodeError:
                        continue
        bm = evalBenchmark.TrainOnlyBM25(docs)
        with self._lock:
            self._bm25 = bm
        return bm

    def list_adjudication_candidates(self, limit: int = 24) -> list[dict[str, Any]]:
        """Pull real held-out & recent warehouse items with automatic 6-bucket recommendations."""
        saved_map = {it["itemId"]: it for it in self.store.list_treatments(limit=500)["items"]}
        holdout = self._load_holdout_sample()
        out: list[dict[str, Any]] = []
        for rec in holdout[: max(1, min(60, int(limit)))]:
            item_id = str(rec.get("id") or "")
            msgs = rec.get("messagesWithoutCompletion") or []
            user_text = ""
            for m in reversed(msgs):
                if isinstance(m, dict) and m.get("role") == "user":
                    user_text = str(m.get("content") or "")
                    break
            ref_text = str(rec.get("referenceCompletion") or "")
            auto = classify_evidence_bucket(
                prompt=user_text,
                response=ref_text,
                product=rec.get("product"),
                model_after=rec.get("modelAfter"),
                is_holdout=False,
            )
            saved = saved_map.get(item_id)
            out.append(
                {
                    "itemId": item_id,
                    "sourceEventId": item_id,
                    "tsUtc": rec.get("tsUtc"),
                    "product": rec.get("product") or "",
                    "modelAfter": rec.get("modelAfter") or "",
                    "dataClass": saved["dataClass"] if saved else auto["dataClass"],
                    "promptPreview": user_text[:220],
                    "recommendedBucket": auto["bucket"],
                    "recommendedReason": auto["reason"],
                    "validUntilUtc": saved["validUntilUtc"] if saved else auto["validUntilUtc"],
                    "decision3ABlocked": auto["decision3ABlocked"],
                    "adjudicatedBucket": saved["bucket"] if saved else None,
                    "adjudicationStatus": saved["adjudicationStatus"] if saved else "pending",
                    "secretHits": auto["screen"]["secretHits"],
                    "piiHits": auto["screen"]["piiHits"],
                }
            )
        return out

    def _find_recorded_eval_item_ids(self) -> list[str]:
        """Collect item IDs that have at least one recorded non-reference candidate output in eval/runs/*.json."""
        runs_dir = self.benchmark_dir / "eval" / "runs"
        if not runs_dir.is_dir():
            return []
        ordered: list[str] = []
        seen: set[str] = set()
        for rf in sorted(runs_dir.glob("*.json"), reverse=True):
            try:
                doc = json.loads(rf.read_text(encoding="utf-8", errors="replace"))
            except Exception:
                continue
            summ = doc.get("summary") or {}
            if str(summ.get("backend") or "") == "reference":
                continue
            rows = doc.get("rows") or doc.get("items") or doc.get("results") or []
            for it in rows:
                iid = str(it.get("id") or "")
                out_txt = str(it.get("output") or it.get("outputPreview") or "")
                if iid and out_txt and iid not in seen:
                    seen.add(iid)
                    ordered.append(iid)
        return ordered

    def _load_case_from_duckdb(self, item_id: str) -> dict[str, Any] | None:
        """Reconstruct a holdout-shaped replay case from corpus.duckdb when an evaluated ID is absent from holdoutSample.jsonl."""
        if not item_id:
            return None
        own_con = None
        cur = None
        try:
            if self.corpus_engine is not None and hasattr(self.corpus_engine, "cursor"):
                cur = self.corpus_engine.cursor()
            elif self.benchmark_dir == DEFAULT_BENCHMARK_DIR and DEFAULT_CORPUS_DB.is_file():
                import duckdb

                own_con = duckdb.connect(str(DEFAULT_CORPUS_DB), read_only=True)
                cur = own_con.cursor()
            else:
                return None
            row = cur.execute(
                """
                SELECT
                  human_id, product, session_id, ts_utc,
                  coalesce(model_after, ''),
                  coalesce(text_typed, ''),
                  coalesce(reply_final_text, next_assistant_text, '')
                FROM human_messages
                WHERE human_id = ?
                LIMIT 1
                """,
                [item_id],
            ).fetchone()
            if not row:
                return None
            ts_val = row[3].isoformat().replace("+00:00", "Z") if hasattr(row[3], "isoformat") else (str(row[3]) if row[3] else None)
            user_txt = str(row[5] or "")
            ref_txt = str(row[6] or "")
            msgs = [{"role": "user", "content": user_txt}]
            screen = screen_and_scrub_cloud_safe(msgs)
            return {
                "id": str(row[0]),
                "taskGroupId": f"{row[1]}:{row[2]}",
                "tsUtc": ts_val,
                "product": str(row[1] or ""),
                "modelAfter": str(row[4] or ""),
                "dataClass": screen["dataClass"],
                "messagesWithoutCompletion": msgs,
                "referenceCompletion": ref_txt,
            }
        except Exception:
            return None
        finally:
            if own_con is not None:
                own_con.close()

    def _list_replay_cases(self, adjudication_queue: list[dict[str, Any]], limit: int = 24) -> list[dict[str, Any]]:
        """Return replayable cases putting recorded evaluated candidates first, then holdout queue items."""
        eval_ids = self._find_recorded_eval_item_ids()
        eval_set = set(eval_ids)
        cases: list[dict[str, Any]] = []
        seen: set[str] = set()

        # First include holdout items that already have recorded candidates
        for q in adjudication_queue:
            iid = str(q.get("itemId") or "")
            if iid and iid in eval_set and iid not in seen:
                seen.add(iid)
                cases.append(
                    {
                        "itemId": iid,
                        "tsUtc": q.get("tsUtc"),
                        "product": q.get("product") or "",
                        "promptPreview": str(q.get("promptPreview") or ""),
                        "hasRecordedCandidates": True,
                    }
                )

        # Next load recorded evaluated IDs from DuckDB (e.g. Dec 10 Qwen4-35B-A3B eval run items)
        missing_eval_ids = [eid for eid in eval_ids if eid not in seen][:12]
        if missing_eval_ids:
            own_con = None
            cur = None
            try:
                if self.corpus_engine is not None and hasattr(self.corpus_engine, "cursor"):
                    cur = self.corpus_engine.cursor()
                elif self.benchmark_dir == DEFAULT_BENCHMARK_DIR and DEFAULT_CORPUS_DB.is_file():
                    import duckdb

                    own_con = duckdb.connect(str(DEFAULT_CORPUS_DB), read_only=True)
                    cur = own_con.cursor()
                if cur is not None:
                    rows = cur.execute(
                        """
                        SELECT human_id, product, ts_utc, left(coalesce(text_typed, ''), 220)
                        FROM human_messages
                        WHERE human_id IN ?
                        """,
                        [missing_eval_ids],
                    ).fetchall()
                    by_id = {str(r[0]): r for r in rows}
                    for eid in missing_eval_ids:
                        r = by_id.get(eid)
                        if not r:
                            continue
                        ts_val = r[2].isoformat().replace("+00:00", "Z") if hasattr(r[2], "isoformat") else (str(r[2]) if r[2] else None)
                        seen.add(eid)
                        cases.append(
                            {
                                "itemId": eid,
                                "tsUtc": ts_val,
                                "product": str(r[1] or ""),
                                "promptPreview": str(r[3] or ""),
                                "hasRecordedCandidates": True,
                            }
                        )
            except Exception:
                pass
            finally:
                if own_con is not None:
                    own_con.close()

        # Fill remaining slots with adjudication queue holdout items
        for q in adjudication_queue:
            iid = str(q.get("itemId") or "")
            if iid and iid not in seen:
                seen.add(iid)
                cases.append(
                    {
                        "itemId": iid,
                        "tsUtc": q.get("tsUtc"),
                        "product": q.get("product") or "",
                        "promptPreview": str(q.get("promptPreview") or ""),
                        "hasRecordedCandidates": False,
                    }
                )
            if len(cases) >= limit:
                break
        return cases[:limit]

    def replay_correction(
        self,
        *,
        item_id: str | None = None,
        custom_prompt: str | None = None,
        system_prompt: str | None = None,
        reveal_outcome: bool = False,
        cloud_safe_only: bool = False,
    ) -> dict[str, Any]:
        """Reconstruct a real past decision with outcome hidden until reveal, comparing memory-only vs candidates."""
        holdout = self._load_holdout_sample()
        selected: dict[str, Any] | None = None
        if item_id:
            selected = next((r for r in holdout if str(r.get("id")) == item_id), None)
            if selected is None:
                selected = self._load_case_from_duckdb(item_id)
        if selected is None and not custom_prompt:
            eval_ids = self._find_recorded_eval_item_ids()
            eval_set = set(eval_ids)
            if eval_set and holdout:
                selected = next((r for r in holdout if str(r.get("id")) in eval_set), None)
            if selected is None and eval_ids:
                for eid in eval_ids[:5]:
                    selected = self._load_case_from_duckdb(eid)
                    if selected is not None:
                        break
            if selected is None and holdout:
                selected = holdout[0]

        sys_text = (system_prompt or prepareBenchmark.WORK_SYSTEM_PROMPT).strip()
        if selected is not None and not custom_prompt:
            raw_msgs = list(selected.get("messagesWithoutCompletion") or [])
            user_prompt = ""
            for m in reversed(raw_msgs):
                if isinstance(m, dict) and m.get("role") == "user":
                    user_prompt = str(m.get("content") or "")
                    break
            base_messages = [{"role": "system", "content": sys_text}] + [
                m for m in raw_msgs if isinstance(m, dict) and m.get("role") != "system"
            ]
            ref_completion = str(selected.get("referenceCompletion") or "")
            meta = {
                "itemId": selected.get("id"),
                "taskGroupId": selected.get("taskGroupId"),
                "tsUtc": selected.get("tsUtc"),
                "product": selected.get("product"),
                "modelAfter": selected.get("modelAfter"),
                "dataClass": selected.get("dataClass"),
            }
        else:
            user_prompt = (custom_prompt or "").strip()
            base_messages = [
                {"role": "system", "content": sys_text},
                {"role": "user", "content": user_prompt},
            ]
            ref_completion = ""
            meta = {
                "itemId": f"custom-{hashlib.sha256(user_prompt.encode('utf-8')).hexdigest()[:10]}",
                "taskGroupId": "custom",
                "tsUtc": _utc_now_iso(),
                "product": "studioPlayground",
                "modelAfter": "none",
                "dataClass": screen_and_scrub_cloud_safe(base_messages)["dataClass"],
            }

        # Memory-only retrieval from strictly earlier train split (zero holdout leakage)
        bm25 = self._get_bm25()
        hits = bm25.query(user_prompt, k=3, cloud_safe_only=cloud_safe_only) if bm25 and user_prompt else []
        augmented_messages = evalBenchmark.augment_messages_with_retrieval(base_messages, hits)

        # Look up any real recorded candidate outputs for this exact holdout item across eval/runs/*.json
        candidates: list[dict[str, Any]] = []
        seen_model_keys: set[tuple[str, str, str]] = set()
        if meta["itemId"]:
            runs_dir = self.benchmark_dir / "eval" / "runs"
            if runs_dir.is_dir():
                for rf in sorted(runs_dir.glob("*.json"), reverse=True):
                    try:
                        doc = json.loads(rf.read_text(encoding="utf-8", errors="replace"))
                    except Exception:
                        continue
                    summ = doc.get("summary") or {}
                    if not reveal_outcome and str(summ.get("backend") or "") == "reference":
                        continue
                    mkey = (
                        str(summ.get("backend") or ""),
                        str(summ.get("model") or ""),
                        str(summ.get("retrieval") or ""),
                    )
                    if mkey in seen_model_keys:
                        continue
                    rows = doc.get("rows") or doc.get("items") or doc.get("results") or []
                    match = next((it for it in rows if str(it.get("id")) == str(meta["itemId"])), None)
                    raw_full_output = str((match or {}).get("output") or "")
                    raw_preview_output = str((match or {}).get("outputPreview") or "")
                    used_preview = (not raw_full_output) and bool(raw_preview_output)
                    output_txt = raw_full_output or raw_preview_output
                    if match and output_txt:
                        seen_model_keys.add(mkey)
                        scores = match.get("scores") or evalBenchmark.score_response(output_txt)
                        candidates.append(
                            {
                                "id": rf.name,
                                "label": f"{Path(str(summ.get('model') or 'model')).name} ({summ.get('retrieval') or 'none'})",
                                "backend": summ.get("backend"),
                                "model": summ.get("model"),
                                "adapterPath": summ.get("adapterPath"),
                                "output": output_txt,
                                "isPreview": used_preview,
                                "previewMaxChars": 400 if used_preview else None,
                                "scores": scores,
                                "latencySec": match.get("elapsedSec") if match.get("elapsedSec") is not None else match.get("latencySec"),
                            }
                        )
                    if len(candidates) >= 3:
                        break

        ref_scores = evalBenchmark.score_response(ref_completion) if ref_completion else None
        classification = classify_evidence_bucket(
            prompt=user_prompt,
            response=ref_completion,
            product=meta.get("product"),
            model_after=meta.get("modelAfter"),
        )
        screen = screen_and_scrub_cloud_safe(augmented_messages, scrub=True)

        return {
            "ok": True,
            "meta": meta,
            "systemPrompt": sys_text,
            "systemPromptChars": len(sys_text),
            "userPrompt": user_prompt,
            "rawMessagesJson": augmented_messages,
            "retrievalHits": [
                {
                    "tsUtc": h.get("tsUtc"),
                    "product": h.get("product"),
                    "bm25Score": h.get("bm25Score"),
                    "promptPreview": str(h.get("prompt") or "")[:180],
                    "replyPreview": str(h.get("reply") or "")[:180],
                }
                for h in hits
            ],
            "candidates": candidates,
            "outcomeHidden": not reveal_outcome,
            "historicalOutcome": ref_completion if reveal_outcome else None,
            "historicalOutcomeScores": ref_scores if reveal_outcome else None,
            "recommendedTreatment": {
                "bucket": classification["bucket"],
                "reason": classification["reason"],
                "validUntilUtc": classification["validUntilUtc"],
                "decision3ABlocked": classification["decision3ABlocked"],
            },
            "cloudSafeScreen": {
                "dataClass": screen["dataClass"],
                "secretHits": screen["secretHits"],
                "piiHits": screen["piiHits"],
                "cloudSafeEligible": screen["cloudSafeEligible"],
            },
        }

    def get_overview(self) -> dict[str, Any]:
        t0 = time.perf_counter()
        manifest: dict[str, Any] = {}
        mpath = self.benchmark_dir / "manifest.json"
        if mpath.is_file():
            try:
                manifest = json.loads(mpath.read_text(encoding="utf-8"))
            except Exception:
                manifest = {}

        tomb = tombstones.load_tombstones(self.manifest_dir) if (self.manifest_dir / "tombstones.json").is_file() else {
            "outboundReady": False,
            "stale": True,
            "forgottenTurnKeys": [],
            "excludedEventIds": [],
        }
        lab_isolation = probe_lab_isolation(gpu_lock_path=self.gpu_lock_path)
        eval_runs = self._scan_eval_runs()
        covenant_ckpts = self._scan_covenant_checkpoints()
        local_models = self._scan_local_models()
        packs = self._scan_verifier_packs()
        cloud_audit = self._audit_cloud_safe_export()
        reasoning_supply = self._scan_reasoning_supply()
        treatments = self.store.list_treatments(limit=100)
        raw_versions = self.store.list_versions()
        ckpt_by_run = {ck["runId"]: ck for ck in covenant_ckpts}
        versions: list[dict[str, Any]] = []
        for ver in raw_versions:
            v = dict(ver)
            run_key = v["versionId"].replace("covenant-", "", 1) if v["versionId"].startswith("covenant-") else v["versionId"]
            linked_ck = ckpt_by_run.get(run_key)
            steps_val = int(linked_ck["steps"]) if linked_ck and linked_ck.get("steps") is not None else None
            is_smoke = bool(
                v["status"] != "active"
                and (
                    (steps_val is not None and steps_val <= 5)
                    or "smoke" in v["versionId"].lower()
                    or "proof" in v["versionId"].lower()
                )
            )
            delta = (
                round(float(v["candidatePass"]) - float(v["memoryBaselinePass"]), 4)
                if v.get("candidatePass") is not None and v.get("memoryBaselinePass") is not None
                else None
            )
            block_reasons: list[str] = []
            if v["status"] != "active":
                if not v["evalPassed"]:
                    block_reasons.append("Held-out eval gate has not passed")
                if not v["tombstoneClean"]:
                    block_reasons.append("Tombstone check is not clean")
                if v.get("retentionGsm8k") is not None and float(v["retentionGsm8k"]) < 0.90:
                    block_reasons.append(f"GSM8K retention {v['retentionGsm8k']:.0%} below 90%")
                if delta is not None and delta < 0:
                    block_reasons.append(f"Candidate trails baseline by {abs(delta):.1%}")
            v["steps"] = steps_val
            v["isSmokeRun"] = is_smoke
            v["deltaVsBaseline"] = delta
            v["blockReasons"] = block_reasons
            versions.append(v)

        active_release = self.store.get_active_release()
        revisions_meta = self.store.list_judgment_revisions(limit=5)
        checkpoint_replays = self.store.list_checkpoint_replays(limit=12)
        adjudication_queue = self.list_adjudication_candidates(limit=18)
        replay_cases = self._list_replay_cases(adjudication_queue, limit=24)

        tinker_venv = HOME / "tinker-first-session" / ".venv"
        tinker_ready = tinker_venv.is_dir()

        recipes = [
            {
                "id": "tinker-zdr-qwen4-distill",
                "name": "Qwen4-35B-A3B Mid-Training Distillation",
                "provider": "Tinker ZDR (Thinking Machines)",
                "group": "cloud_zdr",
                "mode": "Distillation",
                "model": "Qwen/Qwen4-35B-A3B",
                "summary": "Primary Checkpoint 1 companion training on full 32K multi-turn trajectories with qwen4_high_reasoning renderer and capped per-component loss.",
                "hardwareNote": "Tinker 0.43.0 + tinker_cookbook 0.8.2 · Zero Data Retention · full-depth LoRA + weights download to local MLX",
                "configPath": str(HOME / "tinker-first-session" / "pyproject.toml"),
                "cliCommand": (
                    "cd ~/tinker-first-session && "
                    ".venv/bin/python -m tinker_cookbook.recipes.distillation.train --help"
                ),
                "dataClass": "privateZdr",
                "available": tinker_ready,
            },
            {
                "id": "tinker-zdr-qwen4-rlvr",
                "name": "Qwen4-35B-A3B / Qwen3.8-27B Harbor RLVR",
                "provider": "Tinker ZDR (Thinking Machines)",
                "group": "cloud_zdr",
                "mode": "RLVR",
                "model": "Qwen/Qwen4-35B-A3B",
                "summary": "Checkpoint 2 GRPO RLVR over Harbor v1.4 verifiable tasks with floored advantage baseline and -1.0 false-certification penalty.",
                "hardwareNote": "Tinker ZDR · supports Qwen/Qwen4-35B-A3B and Qwen/Qwen3.8-27B · plug-in for covenantClose Harbor exports",
                "configPath": str(HOME / "tinker-first-session" / "pyproject.toml"),
                "cliCommand": (
                    "cd ~/tinker-first-session && "
                    ".venv/bin/python -m tinker_cookbook.recipes.harbor_rl.train --help"
                ),
                "dataClass": "privateZdr",
                "available": tinker_ready,
            },
            {
                "id": "mlx-lora-qwen4-35b",
                "name": "Qwen4-35B-A3B Local Sanity & Parity LoRA",
                "provider": "Local M5 Max (128 GB)",
                "group": "local_mlx",
                "mode": "SFT",
                "model": "Qwen4-35B-A3B-abliterated-MLX-43GB",
                "summary": "Local 32-row overfit sanity checks, 19.8 tok/s inference, and 19/20 greedy adapter conversion parity tests.",
                "hardwareNote": "M5 Max benchmark: 24.6 s/step (8 layers, 51.6 GB RAM); use Tinker ZDR for full-depth 32K runs",
                "configPath": str(self.benchmark_dir / "mlxLoraQwen4_35B_Abliterated.yaml"),
                "cliCommand": (
                    "cd ~/projects/active/corpus-warehouse/v2 && "
                    ".venv-qwen4/bin/mlx_lm.lora --config ~/data/aiCorpus/exports/benchmarkV1/mlxLoraQwen4_35B_Abliterated.yaml"
                ),
                "dataClass": "localOnly",
                "available": (self.benchmark_dir / "mlxLoraQwen4_35B_Abliterated.yaml").is_file(),
            },
            {
                "id": "mlx-lora-qwen38-27b",
                "name": "Qwen3.8-27B Local LoRA SFT",
                "provider": "Local M5 Max (128 GB)",
                "group": "local_mlx",
                "mode": "SFT",
                "model": "mlx-community/Qwen3.8-27B-8bit",
                "summary": "Dense 27B cross-check adapter for local validation and retention comparisons against Qwen4 MoE.",
                "hardwareNote": "Local M5 Max 128 GB · dense 27B 8-bit MLX checkpoint",
                "configPath": str(self.benchmark_dir / "mlxLoraQwen38_27B.yaml"),
                "cliCommand": (
                    "cd ~/projects/active/corpus-warehouse/v2 && "
                    "mlx_lm.lora --config ~/data/aiCorpus/exports/benchmarkV1/mlxLoraQwen38_27B.yaml"
                ),
                "dataClass": "localOnly",
                "available": (self.benchmark_dir / "mlxLoraQwen38_27B.yaml").is_file(),
            },
            {
                "id": "covenant-gigpo-rlvr",
                "name": "CovenantClose Pilot GiGPO RLVR",
                "provider": "Local M5 Max (MLX)",
                "group": "local_mlx",
                "mode": "RLVR",
                "model": "thinkingmachines/Inkling-2-Mini",
                "summary": "Local 2-step smoke-test harness for verifiable corporate close and covenant step-down milestone rewards.",
                "hardwareNote": "Local smoke harness only (37.6 min/step at 115 GB RAM); use Tinker ZDR Harbor RLVR for full training",
                "configPath": str(self.covenant_dir / "runs" / "inklingRlProofV2" / "config.json"),
                "cliCommand": "cd ~/projects/active/covenantClose && MLX_ENABLE_TF32=0 uv run python scripts/train_gigpo.py",
                "dataClass": "localOnly",
                "available": self.covenant_dir.is_dir(),
            },
        ]

        return {
            "ok": True,
            "generatedAtUtc": _utc_now_iso(),
            "queryMs": round((time.perf_counter() - t0) * 1000.0, 1),
            "manifest": manifest,
            "tombstones": {
                "outboundReady": bool(tomb.get("outboundReady", False)),
                "stale": bool(tomb.get("stale", True)),
                "forgottenCount": len(tomb.get("forgottenTurnKeys") or []),
                "excludedEventsCount": len(tomb.get("excludedEventIds") or []),
            },
            "labIsolation": lab_isolation,
            "cloudSafeAudit": cloud_audit,
            "reasoningSupply": reasoning_supply,
            "evidenceBuckets": list(EVIDENCE_BUCKETS),
            "treatmentsSummary": {
                "total": treatments["total"],
                "byBucket": treatments["byBucket"],
                "byStatus": treatments["byStatus"],
            },
            "revisionsSummary": {
                "totalRevisions": revisions_meta["totalRevisions"],
                "totalAssessments": revisions_meta["totalAssessments"],
                "totalRelations": revisions_meta["totalRelations"],
                "recent": revisions_meta["items"],
            },
            "adjudicationQueue": adjudication_queue,
            "replayCases": replay_cases,
            "defaultReplayItemId": replay_cases[0]["itemId"] if replay_cases else (adjudication_queue[0]["itemId"] if adjudication_queue else None),
            "localModels": local_models,
            "recipes": recipes,
            "verifierPacks": packs,
            "evalRuns": eval_runs,
            "checkpointReplays": checkpoint_replays,
            "covenantCheckpoints": covenant_ckpts,
            "agentVersions": versions,
            "activeRelease": active_release,
        }

    @staticmethod
    def _infer_failure_mode(pushback: str) -> str:
        low = (pushback or "").lower()
        if any(k in low for k in ("slop", "garbage", "yikes", "ugly", "generic", "ai-pilled", "color", "green", "cards", "terrible", "em dash", "layout", "design")):
            return "ai_slop_taste"
        if any(k in low for k in ("broken", "doesn't work", "not working", "no open", "error", "failed", "verify", "test", "crash", "bug")):
            return "skipped_verification"
        if any(k in low for k in ("overbuilt", "too much", "simplify", "clunky", "bloat", "unnecessary", "stop adding")):
            return "overbuilt"
        if any(k in low for k in ("wrong", "false", "hallucin", "not true", "made up", "check the actual", "actually")):
            return "wrong_facts"
        return "missed_intent"

    @staticmethod
    def _extract_verifier_hint(reply_text: str) -> str:
        low = (reply_text or "").lower()
        for tok, label in (
            ("cargo test", "cargo test"),
            ("pytest", "pytest"),
            ("unittest", "unittest"),
            ("tsc --noemit", "tsc --noEmit"),
            ("npm run build", "npm run build"),
            ("playwright", "Playwright E2E"),
            ("exit code 0", "exit code 0"),
            ("passed", "test pass"),
        ):
            if tok in low:
                return label
        return "tool verification"

    @staticmethod
    def _discover_board_dbs(boards_root: Path) -> list[tuple[str, Path]]:
        """Discover .teamup/board.sqlite files read-only under boards_root."""
        root = Path(boards_root)
        if not root.is_dir():
            return []
        found: list[tuple[str, Path]] = []
        seen: set[Path] = set()
        direct = root / ".teamup" / "board.sqlite"
        if direct.is_file():
            rp = direct.resolve()
            seen.add(rp)
            found.append((root.name, direct))
        for child in sorted(root.iterdir()):
            if not child.is_dir() or child.name.startswith("."):
                continue
            cand = child / ".teamup" / "board.sqlite"
            if cand.is_file():
                rp = cand.resolve()
                if rp not in seen:
                    seen.add(rp)
                    found.append((child.name, cand))
        return found

    @staticmethod
    def _open_board_readonly(db_path: Path) -> sqlite3.Connection | None:
        try:
            con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=2.0)
            con.row_factory = sqlite3.Row
            return con
        except sqlite3.Error:
            return None

    def _scan_board_interventions(
        self,
        *,
        boards_root: Path,
        limit: int = 24,
        non_anthropic_only: bool = False,
        grades_by_id: dict[str, Any] | None = None,
    ) -> tuple[int, list[dict[str, Any]]]:
        """Read-only scan of board.sqlite interventions across discovered workspaces."""
        grades = grades_by_id or {}
        items: list[dict[str, Any]] = []
        total = 0
        for repo_name, db_path in self._discover_board_dbs(boards_root):
            con = self._open_board_readonly(db_path)
            if con is None:
                continue
            try:
                tables = {
                    r[0]
                    for r in con.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    ).fetchall()
                }
                if "interventions" not in tables:
                    continue
                cols = {r[1] for r in con.execute("PRAGMA table_info(interventions)").fetchall()}
                select_cols = [
                    "intervention_id",
                    "run_id",
                    "participant_id" if "participant_id" in cols else "'' AS participant_id",
                    "launch_id" if "launch_id" in cols else "'' AS launch_id",
                    "provider" if "provider" in cols else "'' AS provider",
                    "provider_session_id" if "provider_session_id" in cols else "'' AS provider_session_id",
                    "state",
                    "delivery_stage" if "delivery_stage" in cols else "'saved' AS delivery_stage",
                    "target_mode" if "target_mode" in cols else "'turn_steer' AS target_mode",
                    "correction_text",
                    "quoted_excerpt" if "quoted_excerpt" in cols else "'' AS quoted_excerpt",
                    "anchor_id" if "anchor_id" in cols else "'' AS anchor_id",
                    "created_at",
                ]
                rows = con.execute(
                    f"SELECT {', '.join(select_cols)} FROM interventions ORDER BY created_at DESC LIMIT ?",
                    (max(1, min(100, int(limit) * 2)),),
                ).fetchall()
                for r in rows:
                    prov = str(r["provider"] or "").strip()
                    d3a = prepareBenchmark.is_anthropic_completion(
                        "claudeCode" if prov.lower() in ("claude", "anthropic") else prov,
                        prov,
                    )
                    if non_anthropic_only and d3a:
                        continue
                    total += 1
                    iv_id = str(r["intervention_id"] or "")
                    pair_id = f"intervention:{iv_id}"
                    corr_txt = str(r["correction_text"] or "")
                    quoted = str(r["quoted_excerpt"] or "")
                    screen = screen_and_scrub_cloud_safe(
                        [{"role": "assistant", "content": quoted[:800]}, {"role": "user", "content": corr_txt[:1000]}]
                    )
                    grade = grades.get(pair_id)
                    if screen["dataClass"] == "droppedSecret" or (grade and grade["verdict"] == "drop"):
                        lgrade = "excluded"
                    elif grade is not None:
                        lgrade = "confirmed"
                    else:
                        lgrade = "weak"
                    heard = [
                        x
                        for x in (
                            iv_id,
                            str(r["launch_id"] or ""),
                            str(r["anchor_id"] or ""),
                            str(r["provider_session_id"] or ""),
                        )
                        if x
                    ]
                    items.append(
                        {
                            "pairId": pair_id,
                            "pairKind": "intervention",
                            "candidateType": "correction_episode",
                            "informationSetConfounded": True,
                            "track1LocalEligible": bool(grade is not None and grade["verdict"] == "dpo_pair"),
                            "track2ExternalEligible": bool((not d3a) and grade is not None and grade["verdict"] == "dpo_pair"),
                            "dpoEligible": bool(grade is not None and grade["verdict"] == "dpo_pair"),
                            "labelGrade": lgrade,
                            "interventionId": iv_id,
                            "boardRepo": repo_name,
                            "runId": str(r["run_id"] or ""),
                            "participantId": str(r["participant_id"] or ""),
                            "launchId": str(r["launch_id"] or ""),
                            "product": "claudeCode" if prov.lower() == "claude" else (prov or "teamup"),
                            "sessionId": str(r["provider_session_id"] or r["run_id"] or ""),
                            "seq": 0,
                            "tsUtc": str(r["created_at"] or ""),
                            "state": str(r["state"] or ""),
                            "deliveryStage": str(r["delivery_stage"] or ""),
                            "targetMode": str(r["target_mode"] or ""),
                            "quotedExcerpt": quoted,
                            "correctionText": corr_txt,
                            "decision3ABlocked": d3a,
                            "dataClass": screen["dataClass"],
                            "inferredFailureMode": self._infer_failure_mode(corr_txt),
                            "heardEventIds": heard,
                            "grade": grade,
                        }
                    )
            except sqlite3.Error:
                continue
            finally:
                con.close()
        items.sort(key=lambda x: str(x.get("tsUtc") or ""), reverse=True)
        return total, items[: max(1, min(60, int(limit)))]

    def _scan_board_findings(
        self,
        *,
        boards_root: Path,
        limit: int = 24,
        non_anthropic_only: bool = False,
        grades_by_id: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Read-only scan of verified/fixed board.sqlite findings (NEVER executes stored proofs)."""
        grades = grades_by_id or {}
        verified_total = 0
        fixed_total = 0
        with_proof_total = 0
        by_repo: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
        all_tasks: list[dict[str, Any]] = []

        for repo_name, db_path in self._discover_board_dbs(boards_root):
            con = self._open_board_readonly(db_path)
            if con is None:
                continue
            try:
                tables = {
                    r[0]
                    for r in con.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    ).fetchall()
                }
                if "findings" not in tables:
                    continue
                cols = {r[1] for r in con.execute("PRAGMA table_info(findings)").fetchall()}
                select_cols = [
                    "id",
                    "thread",
                    "key",
                    "severity",
                    "location",
                    "body",
                    "reporter",
                    "round",
                    "state",
                    "fixer",
                    "commit_sha",
                    "proof",
                    "check_output",
                    "proof_cwd" if "proof_cwd" in cols else "'' AS proof_cwd",
                    "revision" if "revision" in cols else "0 AS revision",
                    "updated_ts",
                ]
                rows = con.execute(
                    f"SELECT {', '.join(select_cols)} FROM findings "
                    "WHERE state IN ('verified', 'fixed') ORDER BY CASE WHEN state='verified' THEN 0 ELSE 1 END, updated_ts DESC"
                ).fetchall()
                for r in rows:
                    st = str(r["state"] or "")
                    proof_cmd = str(r["proof"] or "").strip()
                    check_out = str(r["check_output"] or "").strip()
                    fixer = str(r["fixer"] or "").strip()
                    prod = "claudeCode" if fixer.lower() == "claude" else (fixer or "teamup")
                    d3a = prepareBenchmark.is_anthropic_completion(prod, fixer)
                    if st == "verified":
                        verified_total += 1
                    elif st == "fixed":
                        fixed_total += 1
                    if proof_cmd:
                        with_proof_total += 1
                    if non_anthropic_only and d3a:
                        continue
                    vstatus = (
                        "proof_verified"
                        if (st == "verified" and bool(proof_cmd))
                        else ("proof_fixed_unverified" if (st == "fixed" and bool(proof_cmd)) else "prose_claim_only")
                    )
                    pair_id = f"finding:{repo_name}:{r['thread']}:{r['key']}"
                    body_txt = str(r["body"] or "")
                    screen = screen_and_scrub_cloud_safe(
                        [{"role": "user", "content": body_txt[:1000]}, {"role": "assistant", "content": check_out[:1000]}]
                    )
                    grade = grades.get(pair_id)
                    if screen["dataClass"] == "droppedSecret" or (grade and grade["verdict"] == "drop"):
                        lgrade = "excluded"
                    elif grade is not None or vstatus == "proof_verified":
                        lgrade = "confirmed"
                    else:
                        lgrade = "weak"
                    commit_sha = str(r["commit_sha"] or "").strip()
                    proof_cwd = str(r["proof_cwd"] or "").strip()
                    heard = [x for x in (pair_id, commit_sha) if x]
                    rec = {
                        "pairId": pair_id,
                        "humanId": f"{repo_name}:{r['thread']}:{r['key']}",
                        "pairKind": "rlvr",
                        "sourceKind": "board_finding",
                        "boardRepo": repo_name,
                        "thread": str(r["thread"] or ""),
                        "findingKey": str(r["key"] or ""),
                        "severity": str(r["severity"] or ""),
                        "state": st,
                        "location": str(r["location"] or ""),
                        "product": prod,
                        "sessionId": f"{repo_name}:{r['thread']}",
                        "seq": int(r["id"] or 0),
                        "tsUtc": str(r["updated_ts"] or ""),
                        "turnIndex": int(r["round"] or 0),
                        "modelAfter": fixer,
                        "toolCallsAfter": 0,
                        "cwd": proof_cwd or str(db_path.parent.parent),
                        "gitBranch": "",
                        "commitSha": commit_sha or None,
                        "revision": int(r["revision"] or 0),
                        "proofCommand": proof_cmd,
                        "checkOutputPreview": check_out,
                        "proofExecutable": False,
                        "verificationStatus": vstatus,
                        "labelGrade": lgrade,
                        "decision3ABlocked": d3a,
                        "dataClass": screen["dataClass"],
                        "promptText": f"[{r['severity']}] {r['thread']}/{r['key']} ({r['location']}): {body_txt}",
                        "verifiedReply": (
                            f"Proof ({st}, rev {int(r['revision'] or 0)}): {proof_cmd}\n"
                            f"{check_out}"
                        ).strip(),
                        "verifierHint": self._extract_verifier_hint(proof_cmd or check_out),
                        "heardEventIds": heard,
                        "grade": grade,
                    }
                    by_repo[repo_name.lower()].append(rec)
                    all_tasks.append(rec)
            except sqlite3.Error:
                continue
            finally:
                con.close()

        all_tasks.sort(
            key=lambda x: (
                0 if x["verificationStatus"] == "proof_verified" else 1,
                str(x.get("tsUtc") or ""),
            ),
            reverse=False,
        )
        # Keep verified first, newest first within each tier
        verified_items = sorted(
            [t for t in all_tasks if t["verificationStatus"] == "proof_verified"],
            key=lambda x: str(x.get("tsUtc") or ""),
            reverse=True,
        )
        other_items = sorted(
            [t for t in all_tasks if t["verificationStatus"] != "proof_verified"],
            key=lambda x: str(x.get("tsUtc") or ""),
            reverse=True,
        )
        ordered = (verified_items + other_items)[: max(1, min(60, int(limit)))]
        return {
            "verifiedTotal": verified_total,
            "fixedTotal": fixed_total,
            "withProofTotal": with_proof_total,
            "byRepo": by_repo,
            "tasks": ordered,
        }

    @staticmethod
    def _match_finding_proof(
        *,
        cwd: str,
        prompt_text: str,
        reply_text: str,
        findings_by_repo: dict[str, list[dict[str, Any]]],
    ) -> dict[str, Any] | None:
        """Join a DuckDB RLVR candidate to a verified/fixed board finding without executing any command."""
        if not cwd or not findings_by_repo:
            return None
        cwd_norm = cwd.rstrip("/")
        repo_name = Path(cwd_norm).name.lower() if cwd_norm else ""
        candidates = findings_by_repo.get(repo_name)
        if not candidates:
            for rname, flist in findings_by_repo.items():
                if rname and f"/{rname}" in cwd_norm.lower():
                    candidates = flist
                    break
        if not candidates:
            return None
        hay = f"{prompt_text}\n{reply_text}".lower()
        best: dict[str, Any] | None = None
        for f in candidates:
            fkey = str(f.get("findingKey") or "").lower()
            loc = str(f.get("location") or "").split(":")[0].strip().lower()
            loc_base = Path(loc).name.lower() if loc else ""
            cmd = str(f.get("proofCommand") or "").lower()
            # Match by explicit finding key, referenced file basename, or shared verifier tool + repo cwd
            if (
                (fkey and len(fkey) >= 4 and fkey in hay)
                or (loc_base and len(loc_base) >= 5 and loc_base in hay)
                or (cmd and any(tok in cmd and tok in hay for tok in ("pytest", "unittest", "cargo test", "vitest", "tsc --noemit", "npm run build")))
            ):
                if best is None or (
                    f["verificationStatus"] == "proof_verified"
                    and best["verificationStatus"] != "proof_verified"
                ):
                    best = f
                    if best["verificationStatus"] == "proof_verified" and fkey in hay:
                        break
        if best is None:
            return None
        return {
            "findingPairId": best["pairId"],
            "boardRepo": best["boardRepo"],
            "thread": best["thread"],
            "findingKey": best["findingKey"],
            "state": best["state"],
            "revision": best["revision"],
            "commitSha": best["commitSha"],
            "proofCommand": best["proofCommand"],
            "proofCwd": best["cwd"],
            "checkOutputPreview": best["checkOutputPreview"][:240],
            "verificationStatus": best["verificationStatus"],
            "proofExecutable": False,
        }

    def mine_training_pairs(
        self,
        *,
        limit_dpo: int = 24,
        limit_rlvr: int = 16,
        limit_signals: int = 24,
        offset_dpo: int = 0,
        offset_rlvr: int = 0,
        offset_signals: int = 0,
        non_anthropic_only: bool = False,
        product_filter: str | None = None,
        search_query: str | None = None,
        has_tools_both_sides: bool = False,
        corpus_db_path: Path | None = None,
        boards_root: Path | None = None,
    ) -> dict[str, Any]:
        """Mine correction episodes, typed behavioral signals, board interventions, and proof-verified RLVR."""
        t0 = time.perf_counter()
        grades_info = self.store.list_pair_grades()
        grades_by_id = grades_info["byId"]
        effective_boards_root = Path(boards_root) if boards_root is not None else self.boards_root
        iv_total, board_interventions = self._scan_board_interventions(
            boards_root=effective_boards_root,
            limit=limit_signals,
            non_anthropic_only=non_anthropic_only,
            grades_by_id=grades_by_id,
        )
        findings_scan = self._scan_board_findings(
            boards_root=effective_boards_root,
            limit=limit_rlvr,
            non_anthropic_only=non_anthropic_only,
            grades_by_id=grades_by_id,
        )

        own_con = None
        cur = None
        try:
            if self.corpus_engine is not None and hasattr(self.corpus_engine, "cursor"):
                cur = self.corpus_engine.cursor()
            else:
                import duckdb  # local import keeps lightweight tools fast

                dbp = Path(corpus_db_path or DEFAULT_CORPUS_DB)
                if not dbp.is_file():
                    return {
                        "ok": True,
                        "available": False,
                        "totals": {
                            "dpoPoolTotal": 0,
                            "dpoNonAnthropicTotal": 0,
                            "rlvrPoolTotal": 0,
                            "rlvrNonAnthropicTotal": 0,
                            "behavioralSignalsTotal": 0,
                            "behavioralSignalsByType": {k: 0 for k in BEHAVIORAL_SIGNAL_TYPES},
                            "boardInterventionsTotal": iv_total,
                            "verifiedFindingsTotal": findings_scan["verifiedTotal"],
                            "fixedFindingsTotal": findings_scan["fixedTotal"],
                            "proofVerifiedRlvrCount": len(
                                [t for t in findings_scan["tasks"] if t["verificationStatus"] == "proof_verified"]
                            ),
                            "unflaggedRoutineGrade": "none",
                            "labelGrades": list(LABEL_GRADES),
                            "gradedTotal": grades_info["gradedTotal"],
                            "byVerdict": grades_info["byVerdict"],
                            "byFailureMode": grades_info["byFailureMode"],
                        },
                        "correctionPairs": [],
                        "behavioralSignals": [],
                        "boardInterventions": board_interventions,
                        "rlvrTasks": [],
                        "verifiedFindingTasks": findings_scan["tasks"],
                        "queryMs": round((time.perf_counter() - t0) * 1000.0, 1),
                    }
                own_con = duckdb.connect(str(dbp), read_only=True)
                cur = own_con.cursor()

            hm_cols = {
                str(row[1]) for row in cur.execute("PRAGMA table_info('human_messages')").fetchall()
            }
            has_signal_col = "signal" in hm_cols
            has_rule_col = "rule" in hm_cols
            has_text_raw_col = "text_raw" in hm_cols
            has_ctx_before_col = "context_before" in hm_cols
            has_seq_bounds = "before_seq_from" in hm_cols and "after_seq_to" in hm_cols

            # 1. Exact corpus pool counts (real live numbers)
            dpo_total, dpo_non_anth = cur.execute(
                f"""
                SELECT
                  count(*),
                  count(*) FILTER (WHERE product NOT IN {ANTHROPIC_PRODUCTS_SQL} AND lower(coalesce(model_after, '')) NOT LIKE '%claude%')
                FROM human_messages
                WHERE is_canonical = TRUE
                  AND has_secret = FALSE
                  AND context_has_secret = FALSE
                  AND turn_index >= 2
                  AND length(coalesce(prev_assistant_text, '')) >= 40
                  AND length(coalesce(reply_final_text, next_assistant_text, '')) >= 40
                  AND length(coalesce(text_typed, '')) BETWEEN 12 AND 800
                  AND regexp_matches(lower(text_typed), ?)
                """,
                [CORRECTION_PUSHBACK_SQL_REGEX],
            ).fetchone()

            rlvr_total, rlvr_non_anth = cur.execute(
                f"""
                SELECT
                  count(*),
                  count(*) FILTER (WHERE product NOT IN {ANTHROPIC_PRODUCTS_SQL} AND lower(coalesce(model_after, '')) NOT LIKE '%claude%')
                FROM human_messages
                WHERE is_canonical = TRUE
                  AND has_secret = FALSE
                  AND context_has_secret = FALSE
                  AND tool_calls_after >= 5
                  AND length(coalesce(text_typed, '')) >= 25
                  AND length(coalesce(reply_final_text, next_assistant_text, '')) >= 60
                  AND regexp_matches(lower(coalesce(reply_final_text, next_assistant_text, '')), ?)
                """,
                [VERIFIER_PASS_SQL_REGEX],
            ).fetchone()

            extra_clauses: list[str] = []
            extra_params: list[Any] = []
            if non_anthropic_only:
                extra_clauses.append(
                    f"AND product NOT IN {ANTHROPIC_PRODUCTS_SQL} AND lower(coalesce(model_after, '')) NOT LIKE '%claude%'"
                )
            if product_filter:
                extra_clauses.append("AND product = ?")
                extra_params.append(product_filter)
            q_clean = (search_query or "").strip().lower()
            if q_clean:
                extra_clauses.append(
                    "AND (lower(coalesce(text_typed, '')) LIKE ? OR lower(coalesce(prev_assistant_text, '')) LIKE ? "
                    "OR lower(coalesce(reply_final_text, next_assistant_text, '')) LIKE ? OR lower(coalesce(session_id, '')) LIKE ? "
                    "OR lower(coalesce(cwd, '')) LIKE ?)"
                )
                like_pat = f"%{q_clean}%"
                extra_params.extend([like_pat, like_pat, like_pat, like_pat, like_pat])
            extra_sql = " ".join(extra_clauses)

            tools_before_expr = (
                "coalesce(len(list_filter(context_before, lambda x: x.kind = 'tool_call')), 0)"
                if has_ctx_before_col
                else "0"
            )
            dpo_tools_filter_sql = (
                f"AND tool_calls_after > 0 AND {tools_before_expr} > 0"
                if (has_tools_both_sides and has_ctx_before_col)
                else ("AND tool_calls_after > 0" if has_tools_both_sides else "")
            )
            safe_limit_dpo = max(1, min(200, int(limit_dpo)))
            safe_offset_dpo = max(0, int(offset_dpo))
            safe_limit_rlvr = max(1, min(200, int(limit_rlvr)))
            safe_offset_rlvr = max(0, int(offset_rlvr))
            safe_limit_signals = max(1, min(200, int(limit_signals)))
            safe_offset_signals = max(0, int(offset_signals))

            dpo_filtered_total = int(
                cur.execute(
                    f"""
                    SELECT count(*)
                    FROM human_messages
                    WHERE is_canonical = TRUE
                      AND has_secret = FALSE
                      AND context_has_secret = FALSE
                      AND turn_index >= 2
                      AND length(coalesce(prev_assistant_text, '')) >= 40
                      AND length(coalesce(reply_final_text, next_assistant_text, '')) >= 40
                      AND length(coalesce(text_typed, '')) BETWEEN 12 AND 800
                      AND regexp_matches(lower(text_typed), ?)
                      {extra_sql}
                      {dpo_tools_filter_sql}
                    """,
                    [CORRECTION_PUSHBACK_SQL_REGEX, *extra_params],
                ).fetchone()[0]
                or 0
            )

            # 2. Multi-turn correction episodes (explicitly separated from equivalent-prompt paired DPO)
            seq_bounds_select = (
                "before_seq_from, before_seq_to, after_seq_from, after_seq_to"
                if has_seq_bounds
                else "NULL, NULL, NULL, NULL"
            )
            dpo_rows = cur.execute(
                f"""
                SELECT
                  human_id, product, session_id, seq, ts_utc, turn_index, modality,
                  coalesce(model_before, ''), coalesce(model_after, ''), coalesce(tool_calls_after, 0),
                  coalesce(cwd, ''), coalesce(git_branch, ''),
                  prev_assistant_text, text_typed, coalesce(reply_final_text, next_assistant_text),
                  {tools_before_expr} as tool_calls_before,
                  {seq_bounds_select}
                FROM human_messages
                WHERE is_canonical = TRUE
                  AND has_secret = FALSE
                  AND context_has_secret = FALSE
                  AND turn_index >= 2
                  AND length(coalesce(prev_assistant_text, '')) >= 40
                  AND length(coalesce(reply_final_text, next_assistant_text, '')) >= 40
                  AND length(coalesce(text_typed, '')) BETWEEN 12 AND 800
                  AND regexp_matches(lower(text_typed), ?)
                  {extra_sql}
                  {dpo_tools_filter_sql}
                ORDER BY ts_utc DESC NULLS LAST, human_id DESC
                LIMIT ? OFFSET ?
                """,
                [CORRECTION_PUSHBACK_SQL_REGEX, *extra_params, safe_limit_dpo, safe_offset_dpo],
            ).fetchall()

            correction_pairs: list[dict[str, Any]] = []
            for r in dpo_rows:
                pair_id = f"dpo:{r[0]}"
                product = str(r[1] or "")
                model_after = str(r[8] or "")
                rejected_txt = str(r[12] or "")
                pushback_txt = str(r[13] or "")
                chosen_txt = str(r[14] or "")
                d3a = prepareBenchmark.is_anthropic_completion(product, model_after)
                screen = screen_and_scrub_cloud_safe(
                    [
                        {"role": "assistant", "content": rejected_txt[:1500]},
                        {"role": "user", "content": pushback_txt[:1000]},
                        {"role": "assistant", "content": chosen_txt[:1500]},
                    ]
                )
                grade = grades_by_id.get(pair_id)
                owner_confirmed_dpo = bool(grade is not None and grade["verdict"] == "dpo_pair")
                if screen["dataClass"] == "droppedSecret" or (grade and grade["verdict"] == "drop"):
                    lgrade = "excluded"
                elif grade is not None:
                    lgrade = "confirmed"
                else:
                    lgrade = "weak"
                ts_val = r[4].isoformat().replace("+00:00", "Z") if hasattr(r[4], "isoformat") else (str(r[4]) if r[4] else None)
                correction_pairs.append(
                    {
                        "pairId": pair_id,
                        "humanId": str(r[0]),
                        "pairKind": "dpo",
                        "candidateType": "paired_dpo" if owner_confirmed_dpo else "correction_episode",
                        "informationSetConfounded": True,
                        "track1LocalEligible": bool(owner_confirmed_dpo),
                        "track2ExternalEligible": bool((not d3a) and owner_confirmed_dpo),
                        "dpoEligible": bool(owner_confirmed_dpo),
                        "dpoPromotionRequires": (
                            None if owner_confirmed_dpo else "equivalent_prompt_or_owner_confirmation"
                        ),
                        "labelGrade": lgrade,
                        "product": product,
                        "sessionId": str(r[2] or ""),
                        "seq": int(r[3] or 0),
                        "tsUtc": ts_val,
                        "turnIndex": int(r[5] or 0),
                        "modality": str(r[6] or "typed"),
                        "modelBefore": str(r[7] or ""),
                        "modelAfter": model_after,
                        "toolCallsBefore": int(r[15] or 0),
                        "toolCallsAfter": int(r[9] or 0),
                        "beforeSeqFrom": int(r[16]) if r[16] is not None else None,
                        "beforeSeqTo": int(r[17]) if r[17] is not None else None,
                        "afterSeqFrom": int(r[18]) if r[18] is not None else None,
                        "afterSeqTo": int(r[19]) if r[19] is not None else None,
                        "cwd": str(r[10] or ""),
                        "gitBranch": str(r[11] or ""),
                        "decision3ABlocked": d3a,
                        "dataClass": screen["dataClass"],
                        "rejectedTurn": rejected_txt,
                        "pushbackText": pushback_txt,
                        "chosenTurn": chosen_txt,
                        "inferredFailureMode": self._infer_failure_mode(pushback_txt),
                        "heardEventIds": [str(r[0]), f"{r[2]}:{int(r[3] or 0)}"],
                        "grade": grade,
                    }
                )

            # 2b. Canonical typed behavioral signals (interrupt, toolRejection, undo, feedback) with NO <12-char floor
            sig_counts_by_type = {k: 0 for k in BEHAVIORAL_SIGNAL_TYPES}
            sig_total = 0
            behavioral_signals: list[dict[str, Any]] = []
            sig_filtered_total = 0
            if has_signal_col:
                sig_placeholders = ", ".join("?" for _ in BEHAVIORAL_SIGNAL_TYPES)
                for srow in cur.execute(
                    f"""
                    SELECT signal, count(*)
                    FROM human_messages
                    WHERE is_canonical = TRUE
                      AND has_secret = FALSE
                      AND context_has_secret = FALSE
                      AND signal IN ({sig_placeholders})
                    GROUP BY signal
                    """,
                    list(BEHAVIORAL_SIGNAL_TYPES),
                ).fetchall():
                    st = str(srow[0] or "")
                    cnt = int(srow[1] or 0)
                    if st in sig_counts_by_type:
                        sig_counts_by_type[st] = cnt
                    sig_total += cnt

                sig_filtered_total = int(
                    cur.execute(
                        f"""
                        SELECT count(*)
                        FROM human_messages
                        WHERE is_canonical = TRUE
                          AND has_secret = FALSE
                          AND context_has_secret = FALSE
                          AND signal IN ({sig_placeholders})
                          {extra_sql}
                        """,
                        [*BEHAVIORAL_SIGNAL_TYPES, *extra_params],
                    ).fetchone()[0]
                    or 0
                )

                rule_expr = "coalesce(rule, '')" if has_rule_col else "''"
                raw_expr = "coalesce(text_raw, '')" if has_text_raw_col else "''"
                sig_rows = cur.execute(
                    f"""
                    SELECT
                      human_id, product, session_id, seq, ts_utc, turn_index, modality,
                      signal, {rule_expr}, coalesce(model_before, ''), coalesce(model_after, ''),
                      coalesce(tool_calls_after, 0), coalesce(cwd, ''), coalesce(git_branch, ''),
                      coalesce(prev_assistant_text, ''), coalesce(text_typed, ''), {raw_expr},
                      coalesce(reply_final_text, next_assistant_text, ''),
                      {tools_before_expr} as tool_calls_before
                    FROM human_messages
                    WHERE is_canonical = TRUE
                      AND has_secret = FALSE
                      AND context_has_secret = FALSE
                      AND signal IN ({sig_placeholders})
                      {extra_sql}
                    ORDER BY ts_utc DESC NULLS LAST, human_id DESC
                    LIMIT ? OFFSET ?
                    """,
                    [*BEHAVIORAL_SIGNAL_TYPES, *extra_params, safe_limit_signals, safe_offset_signals],
                ).fetchall()

                for sr in sig_rows:
                    pair_id = f"signal:{sr[0]}"
                    product = str(sr[1] or "")
                    sig_type = str(sr[7] or "")
                    model_after = str(sr[10] or "")
                    prev_txt = str(sr[14] or "")
                    typed_txt = str(sr[15] or "")
                    raw_txt = str(sr[16] or "")
                    recov_txt = str(sr[17] or "")
                    sig_text = typed_txt or raw_txt or f"[{sig_type}]"
                    d3a = prepareBenchmark.is_anthropic_completion(product, model_after)
                    screen = screen_and_scrub_cloud_safe(
                        [
                            {"role": "assistant", "content": prev_txt[:1000]},
                            {"role": "user", "content": sig_text[:600]},
                            {"role": "assistant", "content": recov_txt[:1000]},
                        ]
                    )
                    grade = grades_by_id.get(pair_id)
                    if screen["dataClass"] == "droppedSecret" or (grade and grade["verdict"] == "drop"):
                        lgrade = "excluded"
                    elif grade is not None:
                        lgrade = "confirmed"
                    else:
                        lgrade = "weak"
                    ts_val = sr[4].isoformat().replace("+00:00", "Z") if hasattr(sr[4], "isoformat") else (str(sr[4]) if sr[4] else None)
                    behavioral_signals.append(
                        {
                            "pairId": pair_id,
                            "humanId": str(sr[0]),
                            "pairKind": "signal",
                            "signalType": sig_type,
                            "rule": str(sr[8] or ""),
                            "candidateType": "behavioral_signal",
                            "informationSetConfounded": True,
                            "dpoEligible": False,
                            "labelGrade": lgrade,
                            "product": product,
                            "sessionId": str(sr[2] or ""),
                            "seq": int(sr[3] or 0),
                            "tsUtc": ts_val,
                            "turnIndex": int(sr[5] or 0),
                            "modality": str(sr[6] or "typed"),
                            "modelBefore": str(sr[9] or ""),
                            "modelAfter": model_after,
                            "toolCallsBefore": int(sr[18] or 0),
                            "toolCallsAfter": int(sr[11] or 0),
                            "cwd": str(sr[12] or ""),
                            "gitBranch": str(sr[13] or ""),
                            "decision3ABlocked": d3a,
                            "dataClass": screen["dataClass"],
                            "rejectedTurn": prev_txt,
                            "pushbackText": sig_text,
                            "chosenTurn": recov_txt,
                            "inferredFailureMode": (
                                "skipped_verification"
                                if sig_type in ("toolRejection", "undo")
                                else "missed_intent"
                            ),
                            "heardEventIds": [str(sr[0]), f"{sr[2]}:{int(sr[3] or 0)}"],
                            "grade": grade,
                        }
                    )

            # 3. Verifiable RLVR tool trajectories joined against board.sqlite finding proofs
            rlvr_filtered_total = int(
                cur.execute(
                    f"""
                    SELECT count(*)
                    FROM human_messages
                    WHERE is_canonical = TRUE
                      AND has_secret = FALSE
                      AND context_has_secret = FALSE
                      AND tool_calls_after >= 5
                      AND length(coalesce(text_typed, '')) >= 25
                      AND length(coalesce(reply_final_text, next_assistant_text, '')) >= 60
                      AND regexp_matches(lower(coalesce(reply_final_text, next_assistant_text, '')), ?)
                      {extra_sql}
                    """,
                    [VERIFIER_PASS_SQL_REGEX, *extra_params],
                ).fetchone()[0]
                or 0
            )
            rlvr_rows = cur.execute(
                f"""
                SELECT
                  human_id, product, session_id, seq, ts_utc, turn_index,
                  coalesce(model_after, ''), coalesce(tool_calls_after, 0),
                  coalesce(cwd, ''), coalesce(git_branch, ''),
                  text_typed, coalesce(reply_final_text, next_assistant_text)
                FROM human_messages
                WHERE is_canonical = TRUE
                  AND has_secret = FALSE
                  AND context_has_secret = FALSE
                  AND tool_calls_after >= 5
                  AND length(coalesce(text_typed, '')) >= 25
                  AND length(coalesce(reply_final_text, next_assistant_text, '')) >= 60
                  AND regexp_matches(lower(coalesce(reply_final_text, next_assistant_text, '')), ?)
                  {extra_sql}
                ORDER BY ts_utc DESC NULLS LAST, human_id DESC
                LIMIT ? OFFSET ?
                """,
                [VERIFIER_PASS_SQL_REGEX, *extra_params, safe_limit_rlvr, safe_offset_rlvr],
            ).fetchall()

            rlvr_tasks: list[dict[str, Any]] = []
            proof_joined_count = 0
            for r in rlvr_rows:
                pair_id = f"rlvr:{r[0]}"
                product = str(r[1] or "")
                model_after = str(r[6] or "")
                cwd_val = str(r[8] or "")
                prompt_txt = str(r[10] or "")
                reply_txt = str(r[11] or "")
                d3a = prepareBenchmark.is_anthropic_completion(product, model_after)
                screen = screen_and_scrub_cloud_safe(
                    [
                        {"role": "user", "content": prompt_txt[:1000]},
                        {"role": "assistant", "content": reply_txt[:1500]},
                    ]
                )
                proof_join = self._match_finding_proof(
                    cwd=cwd_val,
                    prompt_text=prompt_txt,
                    reply_text=reply_txt,
                    findings_by_repo=findings_scan["byRepo"],
                )
                vstatus = proof_join["verificationStatus"] if proof_join else "prose_claim_only"
                if vstatus == "proof_verified":
                    proof_joined_count += 1
                grade = grades_by_id.get(pair_id)
                if screen["dataClass"] == "droppedSecret" or (grade and grade["verdict"] == "drop"):
                    lgrade = "excluded"
                elif grade is not None or vstatus == "proof_verified":
                    lgrade = "confirmed"
                else:
                    lgrade = "weak"
                heard = [str(r[0]), f"{r[2]}:{int(r[3] or 0)}"]
                if proof_join and proof_join.get("findingPairId"):
                    heard.append(str(proof_join["findingPairId"]))
                ts_val = r[4].isoformat().replace("+00:00", "Z") if hasattr(r[4], "isoformat") else (str(r[4]) if r[4] else None)
                rlvr_tasks.append(
                    {
                        "pairId": pair_id,
                        "humanId": str(r[0]),
                        "pairKind": "rlvr",
                        "sourceKind": "duckdb_trajectory",
                        "product": product,
                        "sessionId": str(r[2] or ""),
                        "seq": int(r[3] or 0),
                        "tsUtc": ts_val,
                        "turnIndex": int(r[5] or 0),
                        "modelAfter": model_after,
                        "toolCallsAfter": int(r[7] or 0),
                        "cwd": cwd_val,
                        "gitBranch": str(r[9] or ""),
                        "decision3ABlocked": d3a,
                        "dataClass": screen["dataClass"],
                        "promptText": prompt_txt,
                        "verifiedReply": reply_txt,
                        "verifierHint": self._extract_verifier_hint(reply_txt),
                        "verificationStatus": vstatus,
                        "proofJoin": proof_join,
                        "proofExecutable": False,
                        "labelGrade": lgrade,
                        "heardEventIds": heard,
                        "grade": grade,
                    }
                )

            return {
                "ok": True,
                "available": True,
                "totals": {
                    "dpoPoolTotal": int(dpo_total or 0),
                    "dpoNonAnthropicTotal": int(dpo_non_anth or 0),
                    "rlvrPoolTotal": int(rlvr_total or 0),
                    "rlvrNonAnthropicTotal": int(rlvr_non_anth or 0),
                    "behavioralSignalsTotal": sig_total,
                    "behavioralSignalsByType": sig_counts_by_type,
                    "boardInterventionsTotal": iv_total,
                    "verifiedFindingsTotal": findings_scan["verifiedTotal"],
                    "fixedFindingsTotal": findings_scan["fixedTotal"],
                    "proofVerifiedRlvrCount": proof_joined_count + len(
                        [t for t in findings_scan["tasks"] if t["verificationStatus"] == "proof_verified"]
                    ),
                    "unflaggedRoutineGrade": "none",
                    "labelGrades": list(LABEL_GRADES),
                    "gradedTotal": grades_info["gradedTotal"],
                    "byVerdict": grades_info["byVerdict"],
                    "byFailureMode": grades_info["byFailureMode"],
                },
                "pagination": {
                    "dpo": {
                        "offset": safe_offset_dpo,
                        "limit": safe_limit_dpo,
                        "returned": len(correction_pairs),
                        "filteredTotal": dpo_filtered_total,
                        "hasMore": (safe_offset_dpo + len(correction_pairs)) < dpo_filtered_total,
                        "nextOffset": (
                            safe_offset_dpo + len(correction_pairs)
                            if (safe_offset_dpo + len(correction_pairs)) < dpo_filtered_total
                            else None
                        ),
                    },
                    "signals": {
                        "offset": safe_offset_signals,
                        "limit": safe_limit_signals,
                        "returned": len(behavioral_signals),
                        "filteredTotal": sig_filtered_total,
                        "hasMore": (safe_offset_signals + len(behavioral_signals)) < sig_filtered_total,
                        "nextOffset": (
                            safe_offset_signals + len(behavioral_signals)
                            if (safe_offset_signals + len(behavioral_signals)) < sig_filtered_total
                            else None
                        ),
                    },
                    "rlvr": {
                        "offset": safe_offset_rlvr,
                        "limit": safe_limit_rlvr,
                        "returned": len(rlvr_tasks),
                        "filteredTotal": rlvr_filtered_total,
                        "hasMore": (safe_offset_rlvr + len(rlvr_tasks)) < rlvr_filtered_total,
                        "nextOffset": (
                            safe_offset_rlvr + len(rlvr_tasks)
                            if (safe_offset_rlvr + len(rlvr_tasks)) < rlvr_filtered_total
                            else None
                        ),
                    },
                },
                "correctionPairs": correction_pairs,
                "behavioralSignals": behavioral_signals,
                "boardInterventions": board_interventions,
                "rlvrTasks": rlvr_tasks,
                "verifiedFindingTasks": findings_scan["tasks"],
                "queryMs": round((time.perf_counter() - t0) * 1000.0, 1),
            }
        finally:
            if own_con is not None:
                own_con.close()

    def get_episode_inspection(
        self,
        *,
        human_id: str | None = None,
        product: str = "",
        session_id: str = "",
        seq: int | None = None,
        corpus_db_path: Path | None = None,
    ) -> dict[str, Any]:
        """Load untruncated episode timeline, Attempt 1 vs 2 tool diff, and token-loss preview."""
        import episodeInspector

        t0 = time.perf_counter()
        own_con = None
        try:
            if self.corpus_engine is not None and hasattr(self.corpus_engine, "cursor"):
                cur = self.corpus_engine.cursor()
            else:
                import duckdb

                dbp = Path(corpus_db_path or DEFAULT_CORPUS_DB)
                if not dbp.is_file():
                    return {"ok": False, "status": 404, "error": "Corpus DuckDB unavailable."}
                own_con = duckdb.connect(str(dbp), read_only=True)
                cur = own_con.cursor()
            res = episodeInspector.inspect_episode(
                cur,
                human_id=human_id,
                product=product,
                session_id=session_id,
                seq=seq,
            )
            res["queryMs"] = round((time.perf_counter() - t0) * 1000.0, 1)
            return res
        finally:
            if own_con is not None:
                own_con.close()

    def grade_training_pair(
        self,
        *,
        pair_id: str,
        pair_kind: str = "dpo",
        product: str = "",
        session_id: str = "",
        seq: int = 0,
        verdict: str,
        failure_mode: str = "",
        note: str = "",
        prompt_preview: str = "",
        promotion_text: str = "",
        decision3a_blocked: bool = False,
        data_class: str = "localOnly",
        actor: str = "owner",
        request_id: str = "",
        label_grade: str | None = None,
        heard_event_ids: list[str] | None = None,
        relations: list[dict[str, Any]] | None = None,
        allow_threat_override: bool = False,
    ) -> dict[str, Any]:
        tx_res = self.store.grade_and_treat_atomic(
            pair_id=pair_id,
            pair_kind=pair_kind,
            product=product,
            session_id=session_id,
            seq=seq,
            verdict=verdict,
            failure_mode=failure_mode,
            note=note,
            prompt_preview=prompt_preview,
            promotion_text=promotion_text,
            decision3a_blocked=decision3a_blocked,
            data_class=data_class,
            actor=actor,
            request_id=request_id,
            label_grade=label_grade,
            heard_event_ids=heard_event_ids,
            relations=relations,
            allow_threat_override=allow_threat_override,
        )
        if not tx_res.get("ok"):
            return tx_res
        summary = self.store.list_pair_grades()
        return {
            "ok": True,
            "grade": tx_res["grade"],
            "treatment": tx_res["treatment"],
            "revision": tx_res["revision"],
            "labelGrade": tx_res["labelGrade"],
            "heardEventIds": tx_res["heardEventIds"],
            "idempotentReplay": tx_res["idempotentReplay"],
            "gradedTotal": summary["gradedTotal"],
            "byVerdict": summary["byVerdict"],
            "byFailureMode": summary["byFailureMode"],
            "treatmentsSummary": self.store.list_treatments(limit=1)["byBucket"],
        }

    def adjudicate_item(
        self,
        *,
        item_id: str,
        source_event_id: str,
        bucket: str,
        adjudication_status: str = "approved",
        product: str = "",
        prompt_preview: str = "",
        promotion_text: str = "",
        data_class: str = "localOnly",
        valid_until_utc: str | None = None,
        rationale: str = "",
        decision3a_blocked: bool = False,
        actor: str = "owner",
        request_id: str = "",
        label_grade: str | None = None,
        heard_event_ids: list[str] | None = None,
        allow_threat_override: bool = False,
    ) -> dict[str, Any]:
        tx_res = self.store.adjudicate_treatment_atomic(
            item_id=item_id,
            source_event_id=source_event_id,
            bucket=bucket,
            adjudication_status=adjudication_status,
            product=product,
            prompt_preview=prompt_preview,
            promotion_text=promotion_text,
            data_class=data_class,
            valid_until_utc=valid_until_utc,
            rationale=rationale,
            decision3a_blocked=decision3a_blocked,
            actor=actor,
            request_id=request_id,
            label_grade=label_grade,
            heard_event_ids=heard_event_ids,
            allow_threat_override=allow_threat_override,
        )
        if not tx_res.get("ok"):
            return tx_res
        return {
            "ok": True,
            "treatment": tx_res["treatment"],
            "revision": tx_res["revision"],
            "labelGrade": tx_res["labelGrade"],
            "heardEventIds": tx_res["heardEventIds"],
            "idempotentReplay": tx_res["idempotentReplay"],
            "treatmentsSummary": self.store.list_treatments(limit=1)["byBucket"],
        }

    def run_checkpoint_replay(
        self,
        *,
        checkpoint_id: str,
        endpoint_url: str,
        model_name: str,
        source_kind: str = "auto",
        limit: int = 5,
        dry_run: bool = False,
        timeout: float = 45.0,
        num_ctx: int | None = None,
        explicit_cases: list[dict[str, Any]] | None = None,
        boards_root: Path | None = None,
    ) -> dict[str, Any]:
        """Replay recorded decision points against a loopback local Studio checkpoint."""
        import checkpointReplay  # local module in v2/studio

        return checkpointReplay.run_checkpoint_replay(
            self.store,
            checkpoint_id=checkpoint_id,
            endpoint_url=endpoint_url,
            model_name=model_name,
            boards_root=Path(boards_root) if boards_root is not None else self.boards_root,
            benchmark_dir=self.benchmark_dir,
            source_kind=source_kind,
            limit=limit,
            dry_run=dry_run,
            timeout=timeout,
            num_ctx=num_ctx,
            explicit_cases=explicit_cases,
        )
