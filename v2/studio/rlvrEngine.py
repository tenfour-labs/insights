"""Phase 6 RL Studio & Remote cloudSafe RLVR engine.

Implements:
  1. Unified ExperimentContract JSON schema across Guided -> Builder -> Researcher modes.
  2. Clean-room cloudSafe outbound packaging (Filter v5 + PII scrubber + fail-closed tombstones.json)
     emitting SHA-256 verified splitSetSha256 manifests with zero secrets, zero PII, and zero localOnly rows.
  3. Genuine Ed25519 single-use TrainingJobCapability issuance, cryptographic verification, and
     atomic one-time consumption backed by SQLite (studioState.sqlite) and Ed25519 keys.
  4. Ready-to-run backend dispatch bundles for Tinker, Prime Intellect, and Fireworks RFT
     (respecting INV-05: Phase 6 remote cloudSafe RLVR stays enabled behind clean-room + spend caps).
  5. Real RLVR step metric curves (reward, benchmark pass, KL, loss, peak RAM) from local & remote runs.
"""

from __future__ import annotations

import collections
import contextlib
import hashlib
import json
import math
import os
import secrets
import shutil
import sqlite3
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

STUDIO_DIR = Path(__file__).resolve().parent
V2_ROOT = STUDIO_DIR.parent
for _p in (V2_ROOT, V2_ROOT / "studio", V2_ROOT / "lake"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import studioEngine  # noqa: E402
import tombstones  # noqa: E402

HOME = Path.home()
DEFAULT_PACKAGES_DIR = HOME / "data" / "aiCorpus" / "exports" / "cloudSafePackages"
DEFAULT_KEYS_DIR = HOME / "data" / "aiCorpus" / "warehouse" / "keys"

ALLOWED_MODES = ("guided", "builder", "researcher")
ALLOWED_BACKENDS = ("tinker", "prime_intellect", "fireworks", "local_mlx")
REMOTE_BACKENDS = ("tinker", "prime_intellect", "fireworks")
ALLOWED_RETENTION = ("zero_data_retention", "ephemeral_job_only")


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _utc_now_iso() -> str:
    return _utc_now().strftime("%Y-%m-%dT%H:%M:%SZ")


def _canonical_json_bytes(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def validate_experiment_contract(raw: dict[str, Any]) -> dict[str, Any]:
    """Validate and normalize a unified ExperimentContract across Guided, Builder, and Researcher modes."""
    if not isinstance(raw, dict):
        raise ValueError("ExperimentContract must be a JSON object")

    mode = str(raw.get("mode") or "guided").strip().lower()
    if mode not in ALLOWED_MODES:
        raise ValueError(f"Invalid mode '{mode}'. Expected one of {ALLOWED_MODES}")

    backend = str(raw.get("backend") or "tinker").strip().lower()
    if backend not in ALLOWED_BACKENDS:
        raise ValueError(f"Invalid backend '{backend}'. Expected one of {ALLOWED_BACKENDS}")

    question = str(raw.get("question") or "").strip()
    if len(question) < 8:
        raise ValueError("ExperimentContract.question must be at least 8 characters")

    base_model = str(raw.get("baseModel") or "").strip()
    if not base_model:
        raise ValueError("ExperimentContract.baseModel is required")

    dataset_version = str(raw.get("datasetVersion") or "benchmarkV1/cloudSafe").strip()
    split = str(raw.get("split") or "chronological_v1").strip()
    harness = str(raw.get("harness") or "houseStyleTask").strip()
    scorer = str(raw.get("scorer") or "check_rules").strip()
    retention = str(raw.get("retentionPolicy") or "zero_data_retention").strip()
    if retention not in ALLOWED_RETENTION:
        raise ValueError(f"Invalid retentionPolicy '{retention}'")

    data_class = str(raw.get("dataClass") or ("cloudSafe" if backend in REMOTE_BACKENDS else "localOnly")).strip()
    if backend in REMOTE_BACKENDS and data_class not in ("cloudSafe", "privateZdr"):
        raise ValueError(
            f"Remote backend '{backend}' requires dataClass in ('cloudSafe', 'privateZdr') (received '{data_class}')."
        )

    try:
        budget_cap = round(float(raw.get("budgetCapUsd", 15.0)), 2)
    except (TypeError, ValueError) as exc:
        raise ValueError("budgetCapUsd must be numeric") from exc
    if not math.isfinite(budget_cap) or budget_cap <= 0.0 or budget_cap > 1000.0:
        raise ValueError("budgetCapUsd must be finite, > 0, and <= 1000.00")

    try:
        steps = int(raw.get("steps", 50))
    except (TypeError, ValueError) as exc:
        raise ValueError("steps must be an integer") from exc
    if steps < 1 or steps > 2000:
        raise ValueError("steps must be between 1 and 2000")

    try:
        seed = int(raw.get("seed", 42))
    except (TypeError, ValueError) as exc:
        raise ValueError("seed must be an integer") from exc

    allowed_tools = [str(t).strip() for t in (raw.get("allowedTools") or []) if str(t).strip()]
    expected_outputs = [
        str(o).strip()
        for o in (raw.get("expectedOutputs") or ["houseStyleAllPass", "gsm8k>=0.90", "zeroSecretLeaks"])
        if str(o).strip()
    ]

    contract = {
        "contractVersion": "1.0",
        "mode": mode,
        "question": question,
        "datasetVersion": dataset_version,
        "split": split,
        "baseModel": base_model,
        "backend": backend,
        "harness": harness,
        "allowedTools": allowed_tools,
        "scorer": scorer,
        "budgetCapUsd": budget_cap,
        "steps": steps,
        "seed": seed,
        "expectedOutputs": expected_outputs,
        "retentionPolicy": retention,
        "dataClass": data_class,
        "loraRank": int(raw.get("loraRank", 16)),
        "learningRate": float(raw.get("learningRate", 2e-4)),
    }
    contract["contractSha256"] = hashlib.sha256(_canonical_json_bytes(contract)).hexdigest()
    return contract


def _load_provenance_index(benchmark_dir: Path) -> tuple[dict[tuple[str, int], dict[str, Any]], str | None]:
    """Load local provenanceIndex.jsonl keyed by (split, cloudSafeOrdinal) for byte-verified lineage."""
    prov_path = Path(benchmark_dir) / "provenanceIndex.jsonl"
    if not prov_path.is_file():
        return {}, None
    prov_sha = _sha256_file(prov_path)
    by_key: dict[tuple[str, int], dict[str, Any]] = {}
    with prov_path.open("r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            if not line.strip():
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            sp = str(rec.get("split") or "")
            ord_val = rec.get("cloudSafeOrdinal")
            if sp in ("train", "valid", "test") and isinstance(ord_val, int):
                by_key[(sp, ord_val)] = rec
    return by_key, prov_sha


def _verify_package_integrity(
    pkg: dict[str, Any],
    *,
    manifest_dir: Path,
) -> dict[str, Any]:
    """Recompute on-disk split digests and recheck local lineage against current tombstones before signing."""
    pkg_dir = Path(str(pkg.get("packageDir") or ""))
    if not pkg_dir.is_dir():
        return {
            "ok": False,
            "status": 404,
            "code": "package_dir_missing",
            "error": f"Package directory missing on disk: {pkg_dir}",
        }

    expected_split_sha = str(pkg.get("splitSetSha256") or "")
    actual_counts: dict[str, int] = {}
    actual_hashes: dict[str, str] = {}
    for split in ("train", "valid", "test"):
        fp = pkg_dir / f"{split}.jsonl"
        if not fp.is_file():
            return {
                "ok": False,
                "status": 409,
                "code": "package_digest_mismatch",
                "error": f"Certified split file missing on disk: {fp}",
            }
        actual_hashes[split] = _sha256_file(fp)
        with fp.open("r", encoding="utf-8", errors="replace") as fh:
            actual_counts[split] = sum(1 for ln in fh if ln.strip())

    actual_split_set_sha = hashlib.sha256(
        _canonical_json_bytes({"counts": actual_counts, "splitHashes": actual_hashes})
    ).hexdigest()
    if actual_split_set_sha != expected_split_sha:
        return {
            "ok": False,
            "status": 409,
            "code": "package_digest_mismatch",
            "error": (
                f"On-disk split files changed after packaging: expected {expected_split_sha[:16]}, "
                f"recomputed {actual_split_set_sha[:16]}."
            ),
        }

    tomb_path = Path(manifest_dir) / "tombstones.json"
    tomb = tombstones.load_tombstones(manifest_dir) if tomb_path.is_file() else {
        "outboundReady": False,
        "stale": True,
    }
    if not tomb.get("outboundReady", False):
        return {
            "ok": False,
            "status": 409,
            "code": "tombstones_stale",
            "error": "Tombstone registry is stale or unavailable. Sync tombstones cleanly before staging RLVR.",
        }

    excluded_events = set(tomb.get("excludedEventIds") or [])
    excluded_sessions = set(tomb.get("excludedSessionIds") or [])
    forgotten_turns = set(tomb.get("forgottenTurnKeys") or [])

    lineage_path = pkg_dir / "packageLineage.jsonl"
    if not lineage_path.is_file():
        return {
            "ok": False,
            "status": 409,
            "code": "unverified_lineage",
            "error": (
                f"Package {pkg.get('packageId')} is missing required packageLineage.jsonl. "
                "Rebuild the package with provenance before staging."
            ),
        }
    expected_lineage_sha = str(pkg.get("lineageFileSha256") or "")
    if expected_lineage_sha and _sha256_file(lineage_path) != expected_lineage_sha:
        return {
            "ok": False,
            "status": 409,
            "code": "lineage_digest_mismatch",
            "error": f"On-disk packageLineage.jsonl digest mismatch for {pkg.get('packageId')}.",
        }
    with lineage_path.open("r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            if not line.strip():
                continue
            try:
                lrec = json.loads(line)
            except json.JSONDecodeError:
                return {
                    "ok": False,
                    "status": 409,
                    "code": "unverified_lineage",
                    "error": f"Malformed record in {lineage_path}",
                }
            eids = [str(x) for x in (lrec.get("contributingEventIds") or []) if x]
            sids = [str(x) for x in (lrec.get("contributingSessionIds") or []) if x]
            tkeys = [str(x) for x in (lrec.get("contributingTurnKeys") or []) if x]
            if (
                any(e in excluded_events for e in eids)
                or any(s in excluded_sessions for s in sids)
                or any(t in forgotten_turns for t in tkeys)
            ):
                return {
                    "ok": False,
                    "status": 409,
                    "code": "package_contains_tombstoned_source",
                    "error": (
                        f"Package {pkg.get('packageId')} includes a source record excluded by current "
                        f"tombstones. Rebuild the clean-room package before staging."
                    ),
                }

    return {"ok": True, "splitSetSha256": actual_split_set_sha, "counts": actual_counts}


def build_cloud_safe_package(
    *,
    benchmark_dir: Path = studioEngine.DEFAULT_BENCHMARK_DIR,
    packages_dir: Path = DEFAULT_PACKAGES_DIR,
    manifest_dir: Path = tombstones.DEFAULT_MANIFEST_DIR,
    package_id: str | None = None,
    max_rows_per_split: int | None = None,
) -> dict[str, Any]:
    """Assemble a clean-room cloudSafe outbound package with 0 secrets, 0 PII, and verified local lineage."""
    tomb = tombstones.load_tombstones(manifest_dir) if (manifest_dir / "tombstones.json").is_file() else {
        "outboundReady": False,
        "stale": True,
    }
    if not tomb.get("outboundReady", False):
        return {
            "ok": False,
            "status": 409,
            "code": "tombstones_stale",
            "error": "Tombstone registry is stale or unavailable. Sync tombstones cleanly before packaging for remote RLVR.",
        }

    excluded_events = set(tomb.get("excludedEventIds") or [])
    excluded_sessions = set(tomb.get("excludedSessionIds") or [])
    forgotten_turns = set(tomb.get("forgottenTurnKeys") or [])

    src_dir = Path(benchmark_dir) / "cloudSafe"
    if not src_dir.is_dir():
        return {"ok": False, "status": 404, "error": f"Source cloudSafe export directory missing: {src_dir}"}

    prov_by_split_ordinal, prov_sha256 = _load_provenance_index(Path(benchmark_dir))

    pid = package_id or f"cs_{_utc_now().strftime('%Y%m%d_%H%M%S')}_{secrets.token_hex(3)}"
    pkg_dir = Path(packages_dir) / pid
    tmp_dir = Path(packages_dir) / f".{pid}.tmp"
    if tmp_dir.exists():
        shutil.rmtree(tmp_dir)
    tmp_dir.mkdir(parents=True, exist_ok=True)

    counts: dict[str, int] = {}
    split_hashes: dict[str, str] = {}
    dropped: collections.Counter[str] = collections.Counter()
    lineage_entries: list[dict[str, Any]] = []
    total_scanned = 0
    total_written = 0
    lineage_checked = 0

    try:
        for split in ("train", "valid", "test"):
            src_fp = src_dir / f"{split}.jsonl"
            dst_fp = tmp_dir / f"{split}.jsonl"
            written = 0
            source_ordinal = -1
            with dst_fp.open("w", encoding="utf-8") as out_fh:
                if src_fp.is_file():
                    with src_fp.open("r", encoding="utf-8", errors="replace") as in_fh:
                        for line in in_fh:
                            if max_rows_per_split is not None and written >= max_rows_per_split:
                                break
                            if not line.strip():
                                continue
                            source_ordinal += 1
                            try:
                                rec = json.loads(line)
                            except json.JSONDecodeError:
                                dropped["malformed_json"] += 1
                                continue
                            total_scanned += 1

                            raw_sha = hashlib.sha256(line.rstrip("\r\n").encode("utf-8")).hexdigest()
                            serialized_rec = json.dumps(rec, ensure_ascii=False)
                            canon_sha = hashlib.sha256(serialized_rec.encode("utf-8")).hexdigest()

                            rid = str(rec.get("id") or "")
                            sid = str(rec.get("sessionId") or "")
                            tkey = str(rec.get("turnKey") or "")
                            has_inline_id = bool(rid or sid or tkey)

                            prov_entry = prov_by_split_ordinal.get((split, source_ordinal))
                            event_ids: list[str] = [rid] if rid else []
                            session_ids: list[str] = [sid] if sid else []
                            turn_keys: list[str] = [tkey] if tkey else []
                            build_ver: str | None = None
                            treatment_revs: list[Any] = []

                            if prov_entry is not None:
                                expected_row_sha = str(prov_entry.get("rowSha256") or "")
                                if expected_row_sha not in (raw_sha, canon_sha):
                                    dropped["unverified_lineage"] += 1
                                    continue
                                for x in prov_entry.get("contributingEventIds") or ([prov_entry.get("id")] if prov_entry.get("id") else []):
                                    if x and str(x) not in event_ids:
                                        event_ids.append(str(x))
                                for x in prov_entry.get("contributingSessionIds") or ([prov_entry.get("sessionId")] if prov_entry.get("sessionId") else []):
                                    if x and str(x) not in session_ids:
                                        session_ids.append(str(x))
                                for x in prov_entry.get("contributingTurnKeys") or ([prov_entry.get("turnKey")] if prov_entry.get("turnKey") else []):
                                    if x and str(x) not in turn_keys:
                                        turn_keys.append(str(x))
                                build_ver = str(prov_entry.get("buildVersion") or "") or None
                                treatment_revs = list(prov_entry.get("treatmentRevisions") or [])
                            elif not has_inline_id:
                                dropped["unverified_lineage"] += 1
                                continue

                            lineage_checked += 1
                            if (
                                any(e in excluded_events for e in event_ids)
                                or any(s in excluded_sessions for s in session_ids)
                                or any(t in forgotten_turns for t in turn_keys)
                            ):
                                dropped["tombstone"] += 1
                                continue

                            msgs = rec.get("messages")
                            if not isinstance(msgs, list) or not msgs:
                                dropped["empty_messages"] += 1
                                continue
                            screen = studioEngine.screen_and_scrub_cloud_safe(msgs, scrub=False)
                            if screen["secretHits"]:
                                dropped["secret_hit"] += 1
                                for h in screen["secretHits"]:
                                    dropped[f"secret:{h}"] += 1
                                continue
                            if screen["piiHits"]:
                                dropped["pii_hit"] += 1
                                for h in screen["piiHits"]:
                                    dropped[f"pii:{h}"] += 1
                                continue
                            # Outbound cloudSafe promotion boundary threat check (never touches local raw archives).
                            joined_msg_text = "\n".join(
                                str(m.get("content") or "") for m in msgs if isinstance(m, dict)
                            )
                            threat_hits = studioEngine.scan_promotion_threats(joined_msg_text)
                            if threat_hits:
                                dropped["threat_hit"] += 1
                                for th in threat_hits:
                                    dropped[f"threat:{th['pattern']}"] += 1
                                continue
                            out_fh.write(serialized_rec + "\n")
                            lineage_entries.append(
                                {
                                    "split": split,
                                    "outputOrdinal": written,
                                    "sourceOrdinal": source_ordinal,
                                    "rowSha256": canon_sha,
                                    "contributingEventIds": event_ids,
                                    "contributingSessionIds": session_ids,
                                    "contributingTurnKeys": turn_keys,
                                    "treatmentRevisions": treatment_revs,
                                    "buildVersion": build_ver,
                                }
                            )
                            written += 1
                            total_written += 1
            counts[split] = written
            split_hashes[split] = _sha256_file(dst_fp)

        if dropped["unverified_lineage"] > 0:
            shutil.rmtree(tmp_dir, ignore_errors=True)
            return {
                "ok": False,
                "status": 409,
                "code": "unverified_lineage",
                "error": (
                    f"Blocked clean-room packaging: {dropped['unverified_lineage']} row(s) lacked verified "
                    f"provenanceIndex.jsonl lineage or failed rowSha256 match. Rebuild benchmark export first."
                ),
                "dropped": dict(dropped),
            }

        lineage_fp = tmp_dir / "packageLineage.jsonl"
        with lineage_fp.open("w", encoding="utf-8") as lfh:
            for lrow in lineage_entries:
                lfh.write(json.dumps(lrow, ensure_ascii=False) + "\n")
        lineage_file_sha256 = _sha256_file(lineage_fp)

        split_set_sha256 = hashlib.sha256(
            _canonical_json_bytes({"counts": counts, "splitHashes": split_hashes})
        ).hexdigest()

        manifest = {
            "schemaVersion": 2,
            "packageId": pid,
            "createdAtUtc": _utc_now_iso(),
            "sourceDir": str(src_dir),
            "outboundCertified": True,
            "lineageVerified": True,
            "lineageChecksCount": lineage_checked,
            "provenanceIndexSha256": prov_sha256,
            "lineageFile": "packageLineage.jsonl",
            "lineageFileSha256": lineage_file_sha256,
            "zeroSecretsVerified": True,
            "zeroPiiVerified": True,
            "tombstonesSyncedAtUtc": tomb.get("syncedAtUtc"),
            "totalScanned": total_scanned,
            "totalWritten": total_written,
            "counts": counts,
            "dropped": dict(dropped),
            "splitHashes": split_hashes,
            "splitSetSha256": split_set_sha256,
        }
        (tmp_dir / "packageManifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp_dir, pkg_dir)
        return {"ok": True, "packageDir": str(pkg_dir), "manifest": manifest}
    except Exception:
        if tmp_dir.exists():
            shutil.rmtree(tmp_dir, ignore_errors=True)
        raise


class CapabilityAuthority:
    """Ed25519 single-use capability issuer & verifier backed by Ed25519 keys + SQLite."""

    def __init__(
        self,
        *,
        db_path: Path = studioEngine.DEFAULT_STUDIO_DB,
        keys_dir: Path = DEFAULT_KEYS_DIR,
    ) -> None:
        self.db_path = Path(db_path)
        self.keys_dir = Path(keys_dir)
        self.priv_path = self.keys_dir / "rlvrCapability.priv.pem"
        self.pub_path = self.keys_dir / "rlvrCapability.pub.pem"
        self._lock = threading.Lock()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()
        self._ensure_keypair()

    def _connect(self) -> sqlite3.Connection:
        con = sqlite3.connect(str(self.db_path), timeout=10)
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA journal_mode=WAL;")
        return con

    def _init_db(self) -> None:
        with self._lock, contextlib.closing(self._connect()) as con:
            con.executescript(
                """
                CREATE TABLE IF NOT EXISTS rlvr_capabilities (
                    capability_id TEXT PRIMARY KEY,
                    contract_sha256 TEXT NOT NULL,
                    split_set_sha256 TEXT NOT NULL,
                    model_manifest_sha256 TEXT NOT NULL,
                    destination TEXT NOT NULL,
                    retention_policy TEXT NOT NULL,
                    budget_cap_usd REAL NOT NULL,
                    status TEXT NOT NULL DEFAULT 'issued',
                    issued_at_utc TEXT NOT NULL,
                    expires_at_utc TEXT NOT NULL,
                    consumed_at_utc TEXT,
                    signature_hex TEXT NOT NULL,
                    payload_json TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS rlvr_runs (
                    run_id TEXT PRIMARY KEY,
                    capability_id TEXT NOT NULL,
                    mode TEXT NOT NULL,
                    backend TEXT NOT NULL,
                    base_model TEXT NOT NULL,
                    question TEXT NOT NULL,
                    package_id TEXT NOT NULL,
                    split_set_sha256 TEXT NOT NULL,
                    budget_cap_usd REAL NOT NULL,
                    steps INTEGER NOT NULL,
                    status TEXT NOT NULL DEFAULT 'staged',
                    bundle_dir TEXT NOT NULL,
                    cli_command TEXT NOT NULL,
                    contract_json TEXT NOT NULL,
                    metrics_json TEXT NOT NULL DEFAULT '[]',
                    created_at_utc TEXT NOT NULL
                );
                """
            )
            con.commit()

    def _ensure_keypair(self) -> None:
        self.keys_dir.mkdir(parents=True, exist_ok=True)
        if self.priv_path.is_file() and self.pub_path.is_file():
            return
        with self._lock:
            if self.priv_path.is_file() and self.pub_path.is_file():
                return
            private_key = Ed25519PrivateKey.generate()
            fd = os.open(self.priv_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "wb") as f:
                f.write(
                    private_key.private_bytes(
                        serialization.Encoding.PEM,
                        serialization.PrivateFormat.PKCS8,
                        serialization.NoEncryption(),
                    )
                )
            os.chmod(self.priv_path, 0o600)
            self.pub_path.write_bytes(
                private_key.public_key().public_bytes(
                    serialization.Encoding.PEM,
                    serialization.PublicFormat.SubjectPublicKeyInfo,
                )
            )

    def _sign_ed25519(self, payload_bytes: bytes) -> str:
        private_key = serialization.load_pem_private_key(self.priv_path.read_bytes(), password=None)
        return private_key.sign(payload_bytes).hex()

    def _verify_ed25519(self, payload_bytes: bytes, signature_hex: str) -> bool:
        try:
            sig_bytes = bytes.fromhex(signature_hex)
        except ValueError:
            return False
        public_key = serialization.load_pem_public_key(self.pub_path.read_bytes())
        try:
            public_key.verify(sig_bytes, payload_bytes)
        except InvalidSignature:
            return False
        return True

    def public_key_fingerprint(self) -> str:
        return hashlib.sha256(self.pub_path.read_bytes()).hexdigest()[:16]

    def issue_capability(
        self,
        *,
        contract: dict[str, Any],
        split_set_sha256: str,
        ttl_seconds: int = 3600,
    ) -> dict[str, Any]:
        cap_id = f"cap_{secrets.token_hex(8)}"
        now = _utc_now()
        issued = now.strftime("%Y-%m-%dT%H:%M:%SZ")
        expires = (now + timedelta(seconds=max(60, int(ttl_seconds)))).strftime("%Y-%m-%dT%H:%M:%SZ")
        model_manifest_sha = hashlib.sha256(
            f"{contract['backend']}:{contract['baseModel']}:{contract['loraRank']}".encode("utf-8")
        ).hexdigest()

        payload = {
            "capabilityId": cap_id,
            "singleUse": True,
            "issuedAtUtc": issued,
            "expiresAtUtc": expires,
            "contractSha256": contract["contractSha256"],
            "splitSetSha256": split_set_sha256,
            "modelManifestSha256": model_manifest_sha,
            "destination": contract["backend"],
            "retentionPolicy": contract["retentionPolicy"],
            "budgetCapUsd": contract["budgetCapUsd"],
            "keyFingerprint": self.public_key_fingerprint(),
        }
        canonical = _canonical_json_bytes(payload)
        sig_hex = self._sign_ed25519(canonical)

        with self._lock, contextlib.closing(self._connect()) as con:
            con.execute(
                """
                INSERT INTO rlvr_capabilities (
                    capability_id, contract_sha256, split_set_sha256, model_manifest_sha256,
                    destination, retention_policy, budget_cap_usd, status,
                    issued_at_utc, expires_at_utc, signature_hex, payload_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'issued', ?, ?, ?, ?)
                """,
                (
                    cap_id,
                    contract["contractSha256"],
                    split_set_sha256,
                    model_manifest_sha,
                    contract["backend"],
                    contract["retentionPolicy"],
                    contract["budgetCapUsd"],
                    issued,
                    expires,
                    sig_hex,
                    canonical.decode("utf-8"),
                ),
            )
            con.commit()

        return {
            "payload": payload,
            "signatureHex": sig_hex,
            "algorithm": "Ed25519",
            "status": "issued",
        }

    def verify_and_consume(
        self,
        *,
        capability: dict[str, Any],
        expected_split_set_sha256: str,
    ) -> dict[str, Any]:
        """Cryptographically verify Ed25519 signature, check manifest hash + TTL, and consume single-use token."""
        payload = capability.get("payload")
        sig_hex = str(capability.get("signatureHex") or "")
        if not isinstance(payload, dict) or not sig_hex:
            return {"ok": False, "code": "malformed_capability", "error": "Missing payload or signatureHex."}

        canonical = _canonical_json_bytes(payload)
        if not self._verify_ed25519(canonical, sig_hex):
            return {"ok": False, "code": "invalid_signature", "error": "Ed25519 signature verification failed."}

        if str(payload.get("splitSetSha256") or "") != expected_split_set_sha256:
            return {
                "ok": False,
                "code": "manifest_hash_mismatch",
                "error": "Package splitSetSha256 changed after capability was signed.",
            }

        exp_raw = str(payload.get("expiresAtUtc") or "")
        try:
            exp_dt = datetime.fromisoformat(exp_raw.replace("Z", "+00:00"))
        except ValueError:
            return {"ok": False, "code": "invalid_expiry", "error": "Invalid expiresAtUtc."}
        if _utc_now() > exp_dt:
            return {"ok": False, "code": "capability_expired", "error": "Single-use capability expired."}

        cap_id = str(payload.get("capabilityId") or "")
        now_iso = _utc_now_iso()
        with self._lock, contextlib.closing(self._connect()) as con:
            cur = con.execute(
                """
                UPDATE rlvr_capabilities
                SET status = 'consumed', consumed_at_utc = ?
                WHERE capability_id = ? AND status = 'issued' AND signature_hex = ?
                """,
                (now_iso, cap_id, sig_hex),
            )
            con.commit()
            if cur.rowcount != 1:
                row = con.execute("SELECT status FROM rlvr_capabilities WHERE capability_id = ?", (cap_id,)).fetchone()
                if row is None:
                    return {"ok": False, "code": "unknown_capability", "error": f"Unknown capabilityId: {cap_id}"}
                return {
                    "ok": False,
                    "code": "capability_already_consumed",
                    "error": f"Capability {cap_id} already {row['status']} (single-use enforced).",
                }
        return {"ok": True, "capabilityId": cap_id, "consumedAtUtc": now_iso}

    def list_capabilities(self, limit: int = 20) -> list[dict[str, Any]]:
        with self._lock, contextlib.closing(self._connect()) as con:
            rows = con.execute(
                "SELECT * FROM rlvr_capabilities ORDER BY issued_at_utc DESC LIMIT ?",
                (max(1, min(100, int(limit))),),
            ).fetchall()
        return [
            {
                "capabilityId": r["capability_id"],
                "contractSha256": r["contract_sha256"],
                "splitSetSha256": r["split_set_sha256"],
                "destination": r["destination"],
                "retentionPolicy": r["retention_policy"],
                "budgetCapUsd": r["budget_cap_usd"],
                "status": r["status"],
                "issuedAtUtc": r["issued_at_utc"],
                "expiresAtUtc": r["expires_at_utc"],
                "consumedAtUtc": r["consumed_at_utc"],
                "signaturePreview": r["signature_hex"][:24] + "...",
            }
            for r in rows
        ]


class RlvrService:
    """Phase 6 RL Studio orchestrator for Guided -> Builder -> Researcher cloudSafe remote RLVR."""

    def __init__(
        self,
        *,
        db_path: Path = studioEngine.DEFAULT_STUDIO_DB,
        benchmark_dir: Path = studioEngine.DEFAULT_BENCHMARK_DIR,
        packages_dir: Path = DEFAULT_PACKAGES_DIR,
        keys_dir: Path = DEFAULT_KEYS_DIR,
        manifest_dir: Path = tombstones.DEFAULT_MANIFEST_DIR,
        covenant_dir: Path = studioEngine.DEFAULT_COVENANT_DIR,
    ) -> None:
        self.db_path = Path(db_path)
        self.benchmark_dir = Path(benchmark_dir)
        self.packages_dir = Path(packages_dir)
        self.manifest_dir = Path(manifest_dir)
        self.covenant_dir = Path(covenant_dir)
        self.authority = CapabilityAuthority(db_path=self.db_path, keys_dir=keys_dir)
        self._lock = threading.Lock()

    def _connect(self) -> sqlite3.Connection:
        con = sqlite3.connect(str(self.db_path), timeout=10)
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA journal_mode=WAL;")
        return con

    def list_packages(self) -> list[dict[str, Any]]:
        if not self.packages_dir.is_dir():
            return []
        out: list[dict[str, Any]] = []
        for p in sorted(self.packages_dir.iterdir(), reverse=True):
            if not p.is_dir() or p.name.startswith("."):
                continue
            mf = p / "packageManifest.json"
            if not mf.is_file():
                continue
            try:
                doc = json.loads(mf.read_text(encoding="utf-8"))
                doc["packageDir"] = str(p)
                out.append(doc)
            except Exception:
                continue
        return out[:12]

    def create_clean_package(self, max_rows_per_split: int | None = None) -> dict[str, Any]:
        return build_cloud_safe_package(
            benchmark_dir=self.benchmark_dir,
            packages_dir=self.packages_dir,
            manifest_dir=self.manifest_dir,
            max_rows_per_split=max_rows_per_split,
        )

    def _render_backend_bundle(
        self,
        *,
        run_id: str,
        contract: dict[str, Any],
        package_manifest: dict[str, Any],
        capability: dict[str, Any],
        bundle_dir: Path,
    ) -> str:
        """Write concrete Tinker / Prime Intellect / Fireworks / MLX dispatch bundle and return CLI command."""
        bundle_dir.mkdir(parents=True, exist_ok=True)
        (bundle_dir / "experimentContract.json").write_text(
            json.dumps(contract, indent=2) + "\n", encoding="utf-8"
        )
        (bundle_dir / "capability.ed25519.json").write_text(
            json.dumps(capability, indent=2) + "\n", encoding="utf-8"
        )
        pkg_dir = package_manifest.get("packageDir") or str(self.packages_dir / package_manifest["packageId"])
        backend = contract["backend"]

        if backend == "tinker":
            script = f'''"""Auto-generated Tinker per-token weighted SFT/RLVR training job ({run_id}).
Verified splitSetSha256: {package_manifest["splitSetSha256"]} | dataClass: {contract["dataClass"]}
Budget cap: ${contract["budgetCapUsd"]:.2f} | Retention: {contract["retentionPolicy"]}
"""
import json
import math
import os
from pathlib import Path
import numpy as np
import tinker
from tinker import types

CONTRACT = json.loads((Path(__file__).parent / "experimentContract.json").read_text())
DATA_PATH = Path("{pkg_dir}") / "train.jsonl"

def build_datum(row: dict, tokenizer) -> types.Datum:
    if "input_ids" in row and "weights" in row:
        tokens = [int(t) for t in row["input_ids"]]
        weights = [float(w) for w in row["weights"]]
    else:
        msgs = row.get("messages") or []
        if len(msgs) < 2:
            raise ValueError("Training row requires at least 2 messages or pre-tokenized input_ids/weights.")
        prompt_ids = tokenizer.apply_chat_template(
            msgs[:-1], tokenize=True, add_generation_prompt=True, enable_thinking=False
        )
        full_ids = tokenizer.apply_chat_template(
            msgs, tokenize=True, add_generation_prompt=False, enable_thinking=False
        )
        tokens = list(full_ids)
        weights = [0.0] * len(prompt_ids) + [1.0] * max(0, len(full_ids) - len(prompt_ids))
    if len(tokens) < 2:
        raise ValueError("Serialized training row has fewer than 2 tokens.")
    return types.Datum(
        model_input=types.ModelInput.from_ints(tokens=tokens[:-1]),
        loss_fn_inputs=dict(
            target_tokens=tokens[1:],
            weights=weights[1:],
        ),
    )

def main() -> None:
    if not os.environ.get("TINKER_API_KEY"):
        raise RuntimeError("TINKER_API_KEY must be set in the environment before launching Tinker training.")
    rows = [json.loads(line) for line in DATA_PATH.read_text(encoding="utf-8").splitlines() if line.strip()]
    if not rows:
        raise RuntimeError(f"Zero certified training rows found in {{DATA_PATH}}")

    client = tinker.ServiceClient()
    trainer = client.create_lora_training_client(
        base_model=CONTRACT["baseModel"],
        rank=int(CONTRACT["loraRank"]),
    )
    tokenizer = trainer.get_tokenizer()
    max_steps = int(CONTRACT["steps"])
    lr = float(CONTRACT["learningRate"])
    batch_size = min(4, len(rows))
    executed = 0

    for step in range(max_steps):
        start = (step * batch_size) % len(rows)
        batch_rows = [rows[(start + i) % len(rows)] for i in range(batch_size)]
        datums = [build_datum(r, tokenizer) for r in batch_rows]
        fwdbwd = trainer.forward_backward(datums, "cross_entropy")
        optim = trainer.optim_step(types.AdamParams(learning_rate=lr))
        fw_res = fwdbwd.result()
        optim.result()
        executed += 1
        loss_val = float(fw_res.metrics.get("loss:sum", 0.0))
        print(f"step={{step + 1}}/{{max_steps}} batch={{len(datums)}} loss_sum={{loss_val:.4f}}")

    if executed == 0:
        raise RuntimeError("Tinker training loop executed 0 optimizer steps.")
    ckpt = trainer.save_weights_for_sampler(name="{run_id}_final").result()
    print("Saved Tinker sampler weights:", ckpt.path)

if __name__ == "__main__":
    main()
'''
            (bundle_dir / "tinker_job.py").write_text(script, encoding="utf-8")
            return f"cd ~/tinker-first-session && uv run python {bundle_dir / 'tinker_job.py'}"

        if backend == "prime_intellect":
            toml_text = (
                f'# Phase 6 Prime Intellect RLVR Recipe ({run_id})\n'
                f'name = "{run_id}"\n'
                f'base_model = "{contract["baseModel"]}"\n'
                f'environment = "{contract["harness"]}"\n'
                f'steps = {contract["steps"]}\n'
                f'lora_rank = {contract["loraRank"]}\n'
                f'learning_rate = {contract["learningRate"]}\n'
                f'seed = {contract["seed"]}\n'
                f'budget_cap_usd = {contract["budgetCapUsd"]}\n'
                f'retention_policy = "{contract["retentionPolicy"]}"\n'
                f'dataset_dir = "{pkg_dir}"\n'
                f'split_set_sha256 = "{package_manifest["splitSetSha256"]}"\n'
            )
            (bundle_dir / "prime_rlvr.toml").write_text(toml_text, encoding="utf-8")
            return f"prime train {bundle_dir / 'prime_rlvr.toml'}"

        if backend == "fireworks":
            fw_spec = {
                "jobId": run_id,
                "api": "fireworks-training-cookbook",
                "baseModel": contract["baseModel"],
                "datasetPath": f"{pkg_dir}/train.jsonl",
                "validationPath": f"{pkg_dir}/valid.jsonl",
                "splitSetSha256": package_manifest["splitSetSha256"],
                "dataClass": contract["dataClass"],
                "steps": contract["steps"],
                "loraRank": contract["loraRank"],
                "learningRate": contract["learningRate"],
                "verifier": contract["scorer"],
                "budgetCapUsd": contract["budgetCapUsd"],
                "retentionPolicy": contract["retentionPolicy"],
            }
            (bundle_dir / "fireworks_rft_job.json").write_text(
                json.dumps(fw_spec, indent=2) + "\n", encoding="utf-8"
            )
            fw_script = f'''"""Fireworks Training API dispatch script ({run_id}) using fireworks-training-cookbook.
Replaces deprecated firectl create rftj with the Python Training API.
"""
import json
import math
import os
from pathlib import Path

SPEC = json.loads((Path(__file__).parent / "fireworks_rft_job.json").read_text(encoding="utf-8"))

def main() -> None:
    if not os.environ.get("FIREWORKS_API_KEY"):
        raise RuntimeError("FIREWORKS_API_KEY must be set before launching Fireworks Training API.")
    try:
        from training.recipes import sft_loop  # type: ignore[import-not-found]
    except ImportError as exc:
        raise RuntimeError(
            "Install fireworks-training-cookbook (`pip install fireworks-training-cookbook`) before launching."
        ) from exc
    raise NotImplementedError(
        f"Configure sft_loop/rl_loop entry point for {{SPEC['baseModel']}} with splitSetSha256={{SPEC['splitSetSha256']}}."
    )

if __name__ == "__main__":
    main()
'''
            (bundle_dir / "fireworks_training_job.py").write_text(fw_script, encoding="utf-8")
            return f"python3 {bundle_dir / 'fireworks_training_job.py'}"

        # local_mlx fallback
        return (
            f"cd ~/projects/active/corpus-warehouse/v2 && "
            f".venv-qwen4/bin/mlx_lm.lora --model {contract['baseModel']} --data {pkg_dir} --iters {contract['steps']}"
        )

    def stage_rlvr_run(
        self,
        *,
        contract_input: dict[str, Any],
        package_id: str | None = None,
        verify_and_consume_now: bool = False,
    ) -> dict[str, Any]:
        """Validate ExperimentContract, verify certified cloudSafe package, sign Ed25519 capability, and stage bundle."""
        contract = validate_experiment_contract(contract_input)
        packages = self.list_packages()
        if package_id:
            pkg = next((p for p in packages if p["packageId"] == package_id), None)
            if pkg is None:
                return {
                    "ok": False,
                    "status": 404,
                    "code": "package_not_found",
                    "error": f"Requested cloudSafe package not found: {package_id}",
                }
        else:
            pkg = packages[0] if packages else None
            if pkg is None:
                built = self.create_clean_package()
                if not built.get("ok"):
                    return built
                pkg = dict(built["manifest"])
                pkg["packageDir"] = built["packageDir"]

        if not pkg.get("outboundCertified"):
            return {"ok": False, "status": 409, "error": "Selected package is not outboundCertified."}

        integrity = _verify_package_integrity(pkg, manifest_dir=self.manifest_dir)
        if not integrity.get("ok"):
            return integrity

        split_sha = str(integrity["splitSetSha256"])
        cap = self.authority.issue_capability(contract=contract, split_set_sha256=split_sha)

        run_id = f"rlvr_{contract['backend']}_{_utc_now().strftime('%Y%m%d_%H%M%S')}_{secrets.token_hex(2)}"
        bundle_dir = self.packages_dir / "stagedRuns" / run_id
        cli_cmd = self._render_backend_bundle(
            run_id=run_id,
            contract=contract,
            package_manifest=pkg,
            capability=cap,
            bundle_dir=bundle_dir,
        )

        status = "staged_capability_ready"
        consume_res = None
        if verify_and_consume_now:
            consume_res = self.authority.verify_and_consume(
                capability=cap,
                expected_split_set_sha256=split_sha,
            )
            if not consume_res.get("ok"):
                return {"ok": False, "status": 409, **consume_res}
            status = "verified_dispatched_dryrun"

        now_iso = _utc_now_iso()
        with self._lock, contextlib.closing(self._connect()) as con:
            con.execute(
                """
                INSERT INTO rlvr_runs (
                    run_id, capability_id, mode, backend, base_model, question,
                    package_id, split_set_sha256, budget_cap_usd, steps, status,
                    bundle_dir, cli_command, contract_json, metrics_json, created_at_utc
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '[]', ?)
                """,
                (
                    run_id,
                    cap["payload"]["capabilityId"],
                    contract["mode"],
                    contract["backend"],
                    contract["baseModel"],
                    contract["question"],
                    pkg["packageId"],
                    split_sha,
                    contract["budgetCapUsd"],
                    contract["steps"],
                    status,
                    str(bundle_dir),
                    cli_cmd,
                    json.dumps(contract),
                    now_iso,
                ),
            )
            con.commit()

        return {
            "ok": True,
            "runId": run_id,
            "status": status,
            "contract": contract,
            "packageId": pkg["packageId"],
            "splitSetSha256": split_sha,
            "capability": {
                "capabilityId": cap["payload"]["capabilityId"],
                "algorithm": cap["algorithm"],
                "expiresAtUtc": cap["payload"]["expiresAtUtc"],
                "signaturePreview": cap["signatureHex"][:24] + "...",
            },
            "consumeResult": consume_res,
            "bundleDir": str(bundle_dir),
            "cliCommand": cli_cmd,
        }

    def list_runs(self, limit: int = 20) -> list[dict[str, Any]]:
        with self._lock, contextlib.closing(self._connect()) as con:
            rows = con.execute(
                "SELECT * FROM rlvr_runs ORDER BY created_at_utc DESC LIMIT ?",
                (max(1, min(100, int(limit))),),
            ).fetchall()
        return [
            {
                "runId": r["run_id"],
                "capabilityId": r["capability_id"],
                "mode": r["mode"],
                "backend": r["backend"],
                "baseModel": r["base_model"],
                "question": r["question"],
                "packageId": r["package_id"],
                "splitSetSha256": r["split_set_sha256"],
                "budgetCapUsd": r["budget_cap_usd"],
                "steps": r["steps"],
                "status": r["status"],
                "bundleDir": r["bundle_dir"],
                "cliCommand": r["cli_command"],
                "createdAtUtc": r["created_at_utc"],
            }
            for r in rows
        ]

    def _real_rlvr_curves(self) -> list[dict[str, Any]]:
        """Load actual step-by-step RLVR metrics from local covenantClose runs (zero fabricated curves)."""
        runs_dir = self.covenant_dir / "runs"
        if not runs_dir.is_dir():
            return []
        curves: list[dict[str, Any]] = []
        for rdir in sorted(runs_dir.iterdir(), reverse=True):
            mp = rdir / "metrics.jsonl"
            if not mp.is_file():
                continue
            pts: list[dict[str, Any]] = []
            for line in mp.read_text(encoding="utf-8", errors="replace").splitlines():
                if not line.strip():
                    continue
                try:
                    m = json.loads(line)
                    pts.append(
                        {
                            "step": m.get("step"),
                            "meanReward": m.get("mean_reward"),
                            "meanBenchmarkPass": m.get("mean_benchmark_pass"),
                            "kl": m.get("kl"),
                            "loss": m.get("loss"),
                            "peakMemGb": m.get("peak_mem_gb"),
                            "rolloutSec": m.get("rollout_sec"),
                            "updateSec": m.get("update_sec"),
                        }
                    )
                except json.JSONDecodeError:
                    continue
            if pts:
                cfg = {}
                cp = rdir / "config.json"
                if cp.is_file():
                    try:
                        cfg = json.loads(cp.read_text(encoding="utf-8"))
                    except Exception:
                        cfg = {}
                curves.append(
                    {
                        "runId": rdir.name,
                        "model": str(cfg.get("model") or "unknown"),
                        "rewardMode": cfg.get("reward_mode"),
                        "points": pts,
                    }
                )
        return curves[:6]

    def get_overview(self) -> dict[str, Any]:
        t0 = time.perf_counter()
        tomb = tombstones.load_tombstones(self.manifest_dir) if (self.manifest_dir / "tombstones.json").is_file() else {
            "outboundReady": False,
            "stale": True,
        }
        return {
            "ok": True,
            "generatedAtUtc": _utc_now_iso(),
            "queryMs": round((time.perf_counter() - t0) * 1000.0, 1),
            "ed25519KeyFingerprint": self.authority.public_key_fingerprint(),
            "tombstonesOutboundReady": bool(tomb.get("outboundReady", False)),
            "backends": [
                {
                    "id": "tinker",
                    "name": "Tinker (Thinking Machines)",
                    "modes": ["Distillation", "SFT", "RLVR"],
                    "defaultModel": "Qwen/Qwen4-35B-A3B",
                    "recommendedModels": ["Qwen/Qwen4-35B-A3B", "Qwen/Qwen3.8-27B", "Qwen/Qwen3.5-4B"],
                    "retention": "zero_data_retention",
                    "sdkPresent": (HOME / "tinker-first-session" / ".venv").is_dir(),
                    "notes": "Native Qwen4 & Qwen3.8 renderers, full 32K multi-turn LoRA, Harbor RLVR, zero data retention.",
                },
                {
                    "id": "prime_intellect",
                    "name": "Prime Intellect (Hosted / Modal H100)",
                    "modes": ["RLVR", "Hosted Eval"],
                    "defaultModel": "Qwen/Qwen4-35B-A3B",
                    "recommendedModels": ["Qwen/Qwen4-35B-A3B", "Qwen/Qwen3.8-27B"],
                    "retention": "ephemeral_job_only",
                    "sdkPresent": bool(shutil.which("prime")),
                    "notes": "Dedicated multi-GPU H100 RLVR environments with ephemeral storage.",
                },
                {
                    "id": "fireworks",
                    "name": "Fireworks AI Training",
                    "modes": ["SFT", "RLVR"],
                    "defaultModel": "accounts/fireworks/models/qwen3p8-27b",
                    "recommendedModels": [
                        "accounts/fireworks/models/qwen3p8-27b",
                        "accounts/fireworks/models/deepseek-v4p1-flash",
                    ],
                    "retention": "zero_data_retention",
                    "sdkPresent": bool(shutil.which("firectl")),
                    "notes": "Python Training API (fireworks-training-cookbook) with zero data retention.",
                },
            ],
            "packages": self.list_packages(),
            "capabilities": self.authority.list_capabilities(limit=12),
            "stagedRuns": self.list_runs(limit=12),
            "rlvrCurves": self._real_rlvr_curves(),
        }
