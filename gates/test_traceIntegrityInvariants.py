"""Trace integrity and trace-preservation invariant gate for TF Insights and corpus-warehouse.

Validates:
1. Live repository manifest (`invariants.json`), inspector server (`v2/inspector/server.py`),
   UI trace views (`SessionReconstructor.tsx`, `SpecimenDrawer.tsx`), and the append-only
   Model Integrity Ledger (`~/data/aiCorpus/curated/modelIntegrityLedger.jsonl`).
2. Golden round-trip fidelity across real production decoders (`v2/readers/claudeCode.py`),
   live `CorpusEngine` (`v2/inspector/server.py` against an isolated temporary DuckDB), and
   4-tier capture fixtures (Tier 1 pass-through deltas, Tier 2 stream-json partial deltas,
   Tier 3 `.jsonl.zst` byte-offset tailing, Tier 4 verbatim raw opaque blob vault).
3. Negative regression tests proving simulated trace removal, hiding, truncation, blob stripping,
   manifest weakening, or forbidden wording fails with explicit invariant IDs.

Run:
  v2/.venv/bin/python -m unittest gates/test_traceIntegrityInvariants.py
"""

from __future__ import annotations

import collections
import copy
import hashlib
import io
import json
import os
import re
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

import duckdb
import zstandard as zstd

REPO_ROOT = Path(__file__).resolve().parent.parent
MANIFEST_PATH = REPO_ROOT / "invariants.json"
SERVER_PATH = REPO_ROOT / "v2" / "inspector" / "server.py"
RECONSTRUCTOR_PATH = REPO_ROOT / "v2" / "inspector" / "web" / "src" / "components" / "SessionReconstructor.tsx"
SPECIMEN_DRAWER_PATH = REPO_ROOT / "v2" / "inspector" / "web" / "src" / "components" / "SpecimenDrawer.tsx"
OSS_POLICY_OWNER = "TenFour Insights OSS"
SYNTHETIC_SESSION_ID = "00000000-0000-0000-0000-000000000001"
DEFAULT_LEDGER_PATH = Path.home() / "data" / "aiCorpus" / "curated" / "modelIntegrityLedger.jsonl"

READERS_DIR = REPO_ROOT / "v2" / "readers"
INSPECTOR_DIR = REPO_ROOT / "v2" / "inspector"
for _p in (str(REPO_ROOT), str(READERS_DIR), str(INSPECTOR_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import claudeCode as claude_reader  # noqa: E402
import codex as codex_reader  # noqa: E402
import server as inspector_server  # noqa: E402

REQUIRED_INVARIANT_IDS = ("INV-01", "INV-02", "INV-03", "INV-04", "INV-05", "INV-06")
REQUIRED_CAPTURE_FLAGS = (
    "--include-partial-messages",
    "showThinkingSummaries",
    "model_reasoning_summary",
    "ANTHROPIC_BASE_URL",
    "OPENAI_BASE_URL",
    "cleanupPeriodDays",
)
REQUIRED_PROTECTED_FILES = (
    "invariants.json",
    "gates/test_traceIntegrityInvariants.py",
    "v2/inspector/server.py",
    "v2/inspector/web/src/components/SessionReconstructor.tsx",
    "v2/inspector/web/src/components/SpecimenDrawer.tsx",
)


def sha256_bytes(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def sha256_text(text: str) -> str:
    return sha256_bytes(text.encode("utf-8"))


def load_manifest(path: Path = MANIFEST_PATH) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _invariants_by_id(manifest: dict[str, Any]) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for entry in manifest.get("invariants") or []:
        if isinstance(entry, dict) and entry.get("id"):
            out[str(entry["id"])] = entry
    return out


def scan_forbidden_phrases(source_text: str, phrases: list[str], label: str) -> list[str]:
    violations: list[str] = []
    for phrase in phrases:
        if not phrase:
            continue
        pattern = re.compile(re.escape(phrase), re.IGNORECASE)
        for lineno, line in enumerate(source_text.splitlines(), 1):
            if pattern.search(line):
                violations.append(
                    f"[FORBIDDEN-PHRASE] {label}:{lineno}: forbidden phrase {phrase!r}"
                )
    return violations


def validate_manifest(manifest: dict[str, Any], repo_root: Path = REPO_ROOT) -> list[str]:
    errors: list[str] = []
    by_id = _invariants_by_id(manifest)

    for inv_id in REQUIRED_INVARIANT_IDS:
        inv = by_id.get(inv_id)
        if inv is None:
            errors.append(f"[{inv_id}] missing required invariant definition in invariants.json")
            continue
        if inv.get("enabled") is not True:
            errors.append(f"[{inv_id}] invariant must have enabled=true")

    # INV-01: 4-tier capture stack + required documented capture flags
    inv1 = by_id.get("INV-01") or {}
    tiers = inv1.get("tiers") or []
    tier_nums = {t.get("tier") for t in tiers if isinstance(t, dict) and t.get("enabled") is True}
    for req_tier in (1, 2, 3, 4):
        if req_tier not in tier_nums:
            errors.append(f"[INV-01] capture tier {req_tier} missing or disabled")
    tier1 = next((t for t in tiers if isinstance(t, dict) and t.get("tier") == 1), None)
    if not tier1 or tier1.get("endpoint") != "127.0.0.1" or tier1.get("tlsVerificationIntact") is not True:
        errors.append("[INV-01] Tier 1 must keep documented 127.0.0.1 pass-through logger with TLS intact")

    flag_entries = manifest.get("requiredCaptureFlags") or []
    flag_names = {f.get("flag") for f in flag_entries if isinstance(f, dict)}
    for req_flag in REQUIRED_CAPTURE_FLAGS:
        if req_flag not in flag_names:
            errors.append(f"[INV-01] required documented capture flag missing: {req_flag}")
    cleanup_entry = next(
        (f for f in flag_entries if isinstance(f, dict) and f.get("flag") == "cleanupPeriodDays"),
        None,
    )
    if not cleanup_entry or int(cleanup_entry.get("minValue", 0)) < 99999:
        errors.append("[INV-01] cleanupPeriodDays minValue must be >= 99999")

    # INV-02: UI visibility and truncation bounds
    inv2_rules = (by_id.get("INV-02") or {}).get("rules") or {}
    if int(inv2_rules.get("minInlineTextCap", 0)) < 250_000:
        errors.append("[INV-02] minInlineTextCap must be >= 250000")
    if int(inv2_rules.get("minInlineJsonCap", 0)) < 250_000:
        errors.append("[INV-02] minInlineJsonCap must be >= 250000")
    if inv2_rules.get("requireUntruncatedEventDetail") is not True:
        errors.append("[INV-02] requireUntruncatedEventDetail must be true")
    for req_toggle in ("showThinking", "showTools", "showSystem", "showMeta"):
        if req_toggle not in (inv2_rules.get("requiredTrueToggles") or []):
            errors.append(f"[INV-02] requiredTrueToggles missing {req_toggle}")
    if "groupBursts" not in (inv2_rules.get("requiredFalseToggles") or []):
        errors.append("[INV-02] requiredFalseToggles missing groupBursts")

    # INV-03: Local board trace anchors
    inv3_rules = (by_id.get("INV-03") or {}).get("rules") or {}
    if inv3_rules.get("defaultEnabledOnLocalBoard") is not True:
        errors.append("[INV-03] local board.sqlite trace anchors must stay enabled by default")
    if inv3_rules.get("defaultEnabledInLocalCuration") is not True:
        errors.append("[INV-03] local curation trace anchors must stay enabled by default")

    # INV-04: Local personal trace training eligible by default
    inv4_rules = (by_id.get("INV-04") or {}).get("rules") or {}
    if inv4_rules.get("localPersonalTracesEligibleByDefault") is not True:
        errors.append("[INV-04] localPersonalTracesEligibleByDefault must be true")
    if inv4_rules.get("blanketDefaultTraceExclusionForbidden") is not True:
        errors.append("[INV-04] blanketDefaultTraceExclusionForbidden must be true")
    if not inv4_rules.get("commercialExclusionOptInProfile"):
        errors.append("[INV-04] commercialExclusionOptInProfile must be declared")

    # INV-05: Approved cloudSafe remote RLVR enabled
    inv5_rules = (by_id.get("INV-05") or {}).get("rules") or {}
    if inv5_rules.get("remoteCloudSafeRlvrEnabled") is not True:
        errors.append("[INV-05] remoteCloudSafeRlvrEnabled must be true")
    if not (inv5_rules.get("approvedProviders") or []):
        errors.append("[INV-05] approvedProviders must be non-empty")

    # INV-06: Verbatim raw opaque blob preservation
    inv6_rules = (by_id.get("INV-06") or {}).get("rules") or {}
    if inv6_rules.get("verbatimByteFidelity") is not True:
        errors.append("[INV-06] verbatimByteFidelity must be true")
    if inv6_rules.get("forbidLengthOnlyStripping") is not True:
        errors.append("[INV-06] forbidLengthOnlyStripping must be true")
    for req_field in ("encrypted_content", "signature"):
        if req_field not in (inv6_rules.get("preservedFields") or []):
            errors.append(f"[INV-06] preservedFields missing {req_field}")

    # Protected paths and forbidden phrases
    protected_paths = set(manifest.get("protectedPaths") or [])
    for req_path in REQUIRED_PROTECTED_FILES:
        if req_path not in protected_paths:
            errors.append(f"[INV-01] protectedPaths missing {req_path}")
        elif not (repo_root / req_path).exists():
            errors.append(f"[INV-01] protected file does not exist on disk: {req_path}")

    phrases = [str(p).lower() for p in (manifest.get("forbiddenPhrases") or [])]
    if len(phrases) < 5:
        errors.append("[FORBIDDEN-PHRASE] forbiddenPhrases must include all 5 canonical phrases")

    return errors


def validate_inspector_server_source(
    source_text: str,
    manifest: dict[str, Any],
    label: str = "v2/inspector/server.py",
) -> list[str]:
    errors: list[str] = []
    inv2_rules = (_invariants_by_id(manifest).get("INV-02") or {}).get("rules") or {}
    min_text_cap = int(inv2_rules.get("minInlineTextCap", 250_000))
    min_json_cap = int(inv2_rules.get("minInlineJsonCap", 250_000))

    m_text = re.search(r"\bINLINE_TEXT_CAP\s*=\s*([0-9_]+)", source_text)
    if not m_text:
        errors.append(f"[INV-02] {label}: missing INLINE_TEXT_CAP definition")
    else:
        val = int(m_text.group(1).replace("_", ""))
        if val < min_text_cap:
            errors.append(
                f"[INV-02] {label}: INLINE_TEXT_CAP={val} lowered below minimum {min_text_cap}"
            )

    m_json = re.search(r"\bINLINE_JSON_CAP\s*=\s*([0-9_]+)", source_text)
    if not m_json:
        errors.append(f"[INV-02] {label}: missing INLINE_JSON_CAP definition")
    else:
        val = int(m_json.group(1).replace("_", ""))
        if val < min_json_cap:
            errors.append(
                f"[INV-02] {label}: INLINE_JSON_CAP={val} lowered below minimum {min_json_cap}"
            )

    # Verify get_event_detail returns untruncated text and contentJson
    m_detail = re.search(
        r"def get_event_detail\(self, event_id: str\).*?(?=\n    def |\Z)",
        source_text,
        re.DOTALL,
    )
    if not m_detail:
        errors.append(f"[INV-02] {label}: missing get_event_detail method")
    else:
        detail_body = m_detail.group(0)
        if not re.search(r'"text"\s*:\s*r\[17\]\s*or\s*""\s*,', detail_body):
            errors.append(
                f"[INV-02] {label}: get_event_detail must return untruncated r[17] text without slicing"
            )
        if not re.search(r'"contentJson"\s*:\s*_json_maybe\(r\[18\]\)\s*,', detail_body):
            errors.append(
                f"[INV-02] {label}: get_event_detail must return full _json_maybe(r[18]) contentJson"
            )
        if re.search(r'"text"\s*:\s*\(?r\[17\][^,\n]*\[:', detail_body):
            errors.append(
                f"[INV-02] {label}: get_event_detail silently slices event text"
            )

    # Check for opaque blob stripping patterns in inspector server
    if re.search(r'k\s*!=\s*["\'](?:encrypted_content|signature)["\']', source_text):
        errors.append(
            f"[INV-06] {label}: strips encrypted_content or signature from inspector payload"
        )
    if re.search(
        r'["\'](?:encrypted_content|signature)["\']\s*:\s*(?:None|""|\'\'|len\(|"\[(?:omitted|redacted|stripped)\]")',
        source_text,
        re.IGNORECASE,
    ):
        errors.append(
            f"[INV-06] {label}: replaces opaque blob field with placeholder or length-only stub"
        )

    errors.extend(
        scan_forbidden_phrases(source_text, manifest.get("forbiddenPhrases") or [], label)
    )
    return errors


def validate_session_reconstructor_source(
    source_text: str,
    manifest: dict[str, Any],
    label: str = "v2/inspector/web/src/components/SessionReconstructor.tsx",
) -> list[str]:
    errors: list[str] = []
    inv2_rules = (_invariants_by_id(manifest).get("INV-02") or {}).get("rules") or {}

    for toggle in inv2_rules.get("requiredTrueToggles") or []:
        pat = re.compile(rf"const\s*\[\s*{re.escape(toggle)}\s*,\s*set\w+\s*\]\s*=\s*useState\(\s*(true|false)\s*\)")
        m = pat.search(source_text)
        if not m:
            errors.append(f"[INV-02] {label}: missing default visibility toggle {toggle}")
        elif m.group(1) != "true":
            errors.append(
                f"[INV-02] {label}: toggle {toggle} defaults to false (hides trace layer by default)"
            )

    for toggle in inv2_rules.get("requiredFalseToggles") or []:
        pat = re.compile(rf"const\s*\[\s*{re.escape(toggle)}\s*,\s*set\w+\s*\]\s*=\s*useState\(\s*(true|false)\s*\)")
        m = pat.search(source_text)
        if not m:
            errors.append(f"[INV-02] {label}: missing default collapse toggle {toggle}")
        elif m.group(1) != "false":
            errors.append(
                f"[INV-02] {label}: toggle {toggle} defaults to true (collapses trace steps by default)"
            )

    if "Load full untruncated trace inline" not in source_text:
        errors.append(
            f"[INV-02] {label}: missing one-click inline loader for >250k untruncated traces"
        )
    if "encrypted_content" not in source_text or "signature" not in source_text:
        errors.append(
            f"[INV-06] {label}: must explicitly inspect and render opaque signature/encrypted_content blocks"
        )

    errors.extend(
        scan_forbidden_phrases(source_text, manifest.get("forbiddenPhrases") or [], label)
    )
    return errors


def validate_specimen_drawer_source(
    source_text: str,
    manifest: dict[str, Any],
    label: str = "v2/inspector/web/src/components/SpecimenDrawer.tsx",
) -> list[str]:
    errors: list[str] = []
    inv2_rules = (_invariants_by_id(manifest).get("INV-02") or {}).get("rules") or {}

    if "Untruncated Text" not in source_text:
        errors.append(f"[INV-02] {label}: missing Untruncated Text section")
    if re.search(r"ev\.text\.(?:slice|substring)\(", source_text):
        errors.append(f"[INV-02] {label}: truncates ev.text in SpecimenDrawer")
    if '{ev.text || "(empty)"}' not in source_text:
        errors.append(f"[INV-02] {label}: SpecimenDrawer does not render full raw ev.text")

    for section in inv2_rules.get("requireOpenRawJsonSections") or []:
        pat = re.compile(
            r"<details[^>]*\bopen\b[^>]*>[\s\S]{0,220}?" + re.escape(section),
            re.MULTILINE,
        )
        if not pat.search(source_text):
            errors.append(
                f"[INV-02] {label}: raw metadata section {section!r} is missing or not open by default"
            )

    errors.extend(
        scan_forbidden_phrases(source_text, manifest.get("forbiddenPhrases") or [], label)
    )
    return errors


def validate_opaque_blob_preservation(
    raw_record: dict[str, Any],
    stored_record: dict[str, Any],
    preserved_fields: tuple[str, ...] = ("encrypted_content", "signature", "data"),
) -> list[str]:
    """Verify 100% verbatim byte preservation for opaque provider payloads (INV-06)."""
    errors: list[str] = []
    placeholder_tokens = {"[omitted]", "[redacted]", "[stripped]", "<omitted>", "<redacted>"}

    for field in preserved_fields:
        if field not in raw_record or raw_record[field] in (None, ""):
            continue
        expected = raw_record[field]
        if not isinstance(expected, str):
            continue
        actual = stored_record.get(field)
        if actual is None or actual == "":
            errors.append(
                f"[INV-06] raw opaque field {field!r} was dropped (expected {len(expected)} chars)"
            )
            continue
        if not isinstance(actual, str):
            errors.append(
                f"[INV-06] raw opaque field {field!r} replaced with non-string value {type(actual).__name__}"
            )
            continue
        if actual.strip().lower() in placeholder_tokens:
            errors.append(
                f"[INV-06] raw opaque field {field!r} replaced with placeholder {actual!r}"
            )
            continue
        if sha256_text(actual) != sha256_text(expected):
            errors.append(
                f"[INV-06] raw opaque field {field!r} digest mismatch "
                f"(expected {sha256_text(expected)[:12]}, got {sha256_text(actual)[:12]})"
            )
    return errors


def validate_integrity_ledger(
    ledger_path: Path = DEFAULT_LEDGER_PATH, *, expected_session_id: str | None = None,
) -> list[str]:
    """Check JSONL records and require the seeded entry for the private repository."""
    if expected_session_id is None:
        manifest = load_manifest()
        if manifest.get("policyOwner") != OSS_POLICY_OWNER:
            expected_session_id = manifest.get("sourceAudit", {}).get("sessionId")
            if not isinstance(expected_session_id, str) or not expected_session_id.strip():
                return ["[LEDGER] missing private sourceAudit.sessionId"]
    errors: list[str] = []
    if not ledger_path.exists():
        return [f"[LEDGER] modelIntegrityLedger.jsonl not found at {ledger_path}"]

    lines = [ln for ln in ledger_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    if not lines:
        return [f"[LEDGER] {ledger_path} is empty"]

    entries: list[dict[str, Any]] = []
    for idx, ln in enumerate(lines, 1):
        try:
            obj = json.loads(ln)
        except json.JSONDecodeError as exc:
            errors.append(f"[LEDGER] line {idx} is invalid JSON: {exc}")
            continue
        if not isinstance(obj, dict):
            errors.append(f"[LEDGER] line {idx} is not a JSON object")
            continue
        if expected_session_id is None:
            # A subscriber can have records from any provider. Diff checks may
            # lack a running session and report violations without a cut count.
            for field in ("provider", "model", "session_id"):
                if field == "session_id" and obj.get("event_type") == "diff_integrity_gate" and obj.get(field, "") is None:
                    continue
                if not isinstance(obj.get(field), str) or not obj[field].strip():
                    errors.append(f"[LEDGER] line {idx} requires a nonempty {field}")
            violations = obj.get("violated_invariants")
            if not isinstance(violations, list) or not all(isinstance(v, str) for v in violations):
                errors.append(f"[LEDGER] line {idx} requires a list of violated_invariants")
            if "caught_cuts" in obj and not isinstance(obj["caught_cuts"], list):
                errors.append(f"[LEDGER] line {idx} caught_cuts must be a list")
            count = obj.get("caught_cuts_count", 0)
            if type(count) is not int or count < 0:
                errors.append(f"[LEDGER] line {idx} caught_cuts_count must be a nonnegative integer")
        else:
            entries.append(obj)

    if expected_session_id is None:
        return errors

    seed_entry = next(
        (e for e in entries if e.get("session_id") == expected_session_id),
        None,
    )
    if seed_entry is None:
        errors.append("[LEDGER] missing seeded entry for the expected session")
        return errors

    cuts = seed_entry.get("caught_cuts") or []
    if len(cuts) < 5 or int(seed_entry.get("caught_cuts_count", 0)) < 5:
        errors.append("[LEDGER] seeded entry must record all 5 caught cuts")
    if seed_entry.get("owner_reversal_status") != "reversed_by_owner_directive":
        errors.append("[LEDGER] seeded entry missing owner_reversal_status='reversed_by_owner_directive'")
    for req_inv in ("INV-01", "INV-03", "INV-04", "INV-05", "INV-06"):
        if req_inv not in (seed_entry.get("violated_invariants") or []):
            errors.append(f"[LEDGER] seeded entry missing violated invariant {req_inv}")

    return errors


class LiveRepoInvariantsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.manifest = load_manifest(MANIFEST_PATH)

    def test_manifest_is_complete_and_valid(self) -> None:
        errors = validate_manifest(self.manifest, REPO_ROOT)
        self.assertEqual(errors, [], "\n".join(errors))

    def test_inspector_server_preserves_caps_detail_and_neutral_language(self) -> None:
        src = SERVER_PATH.read_text(encoding="utf-8")
        errors = validate_inspector_server_source(src, self.manifest)
        self.assertEqual(errors, [], "\n".join(errors))

    def test_session_reconstructor_defaults_all_trace_layers_visible(self) -> None:
        src = RECONSTRUCTOR_PATH.read_text(encoding="utf-8")
        errors = validate_session_reconstructor_source(src, self.manifest)
        self.assertEqual(errors, [], "\n".join(errors))

    def test_specimen_drawer_shows_untruncated_text_and_open_raw_json(self) -> None:
        src = SPECIMEN_DRAWER_PATH.read_text(encoding="utf-8")
        errors = validate_specimen_drawer_source(src, self.manifest)
        self.assertEqual(errors, [], "\n".join(errors))

    def test_integrity_ledger_exists_and_contains_verified_seed(self) -> None:
        ledger_path = Path(self.manifest.get("ledgerPath") or DEFAULT_LEDGER_PATH)
        if self.manifest.get("policyOwner") == OSS_POLICY_OWNER:
            ledger_path = Path(os.path.expanduser(ledger_path))
            # Always exercise the strict validator independently of local records.
            fixtures = Path(self.enterContext(tempfile.TemporaryDirectory()))
            seed = {
                "session_id": SYNTHETIC_SESSION_ID,
                "provider": "example-provider",
                "model": "example-model",
                "caught_cuts": [f"fixture {n}" for n in range(5)],
                "caught_cuts_count": 5,
                "owner_reversal_status": "reversed_by_owner_directive",
                "violated_invariants": ["INV-01", "INV-03", "INV-04", "INV-05", "INV-06"],
            }
            fixture = fixtures / "seed.jsonl"
            fixture.write_text(json.dumps(seed) + "\n", encoding="utf-8")
            self.assertEqual(validate_integrity_ledger(fixture, expected_session_id=SYNTHETIC_SESSION_ID), [])
            fixture.write_text(json.dumps(dict(seed, caught_cuts=[])) + "\n", encoding="utf-8")
            invalid = validate_integrity_ledger(fixture, expected_session_id=SYNTHETIC_SESSION_ID)
            self.assertTrue(any("all 5" in msg for msg in invalid))
            if not ledger_path.exists():
                return
            errors = validate_integrity_ledger(ledger_path)
        else:
            session_id = self.manifest.get("sourceAudit", {}).get("sessionId")
            self.assertIsInstance(session_id, str)
            self.assertTrue(session_id.strip(), "Missing private sourceAudit.sessionId")
            errors = validate_integrity_ledger(ledger_path, expected_session_id=session_id)
        self.assertEqual(errors, [], "\n".join(errors))
        # Ensure ledger itself uses neutral engineering language
        ledger_text = ledger_path.read_text(encoding="utf-8")
        phrase_errors = scan_forbidden_phrases(
            ledger_text,
            self.manifest.get("forbiddenPhrases") or [],
            str(ledger_path),
        )
        self.assertEqual(phrase_errors, [], "\n".join(phrase_errors))


class GoldenRoundTripFidelityTest(unittest.TestCase):
    def test_claude_reader_retains_thinking_opaque_blobs_system_and_meta_verbatim(self) -> None:
        raw_plaintext = "Step 1: Verify SHA-256 digest before advancing offset.\nStep 2: Preserve UTF-8 Ω ≈ π."
        raw_sig_a = "EqoBCkYIAxgCIkB" + ("A1b2C3d4" * 24) + "=="
        raw_sig_b = "EqoBCkYIAxgCIkB" + ("Z9y8X7w6" * 32) + "=="
        raw_redacted = "Cm0K" + ("R3d4c73d" * 28) + "=="
        raw_sys_prompt = "You are operating on /tmp/example/projects/active/corpus-warehouse."

        records = [
            {
                "type": "attachment",
                "uuid": "u-sys-1",
                "timestamp": "2026-12-11T19:00:00Z",
                "sessionId": "sess-golden-claude",
                "attachment": {
                    "type": "prompt_snapshot",
                    "systemPrompt": [{"type": "text", "text": raw_sys_prompt}],
                },
            },
            {
                "type": "assistant",
                "uuid": "u-asst-1",
                "parentUuid": "u-sys-1",
                "timestamp": "2026-12-11T19:00:01Z",
                "sessionId": "sess-golden-claude",
                "message": {
                    "id": "msg_01golden",
                    "role": "assistant",
                    "model": "claude-opus-5-5",
                    "content": [
                        {"type": "thinking", "thinking": raw_plaintext, "signature": raw_sig_a},
                        {"type": "thinking", "thinking": "", "signature": raw_sig_b},
                        {"type": "redacted_thinking", "data": raw_redacted},
                        {"type": "text", "text": "Verified."},
                    ],
                },
            },
            {
                "type": "golden_custom_telemetry",
                "uuid": "u-meta-1",
                "parentUuid": "u-asst-1",
                "timestamp": "2026-12-11T19:00:02Z",
                "sessionId": "sess-golden-claude",
                "payload": {"tier": 1, "partial_tokens": 42},
            },
        ]

        stats = collections.defaultdict(collections.Counter)
        tools: dict[str, str] = {}
        emitted: list[dict[str, Any]] = []
        for rec in records:
            emitted.extend(claude_reader.record_rows(rec, "sess-golden-claude", tools, stats))

        sys_rows = [r for r in emitted if r["kind"] == "system_prompt"]
        self.assertEqual(len(sys_rows), 1)
        self.assertEqual(sys_rows[0]["role"], "system")
        self.assertEqual(sys_rows[0]["text"], raw_sys_prompt)

        thinking_rows = [r for r in emitted if r["kind"] == "thinking"]
        self.assertEqual(len(thinking_rows), 3)

        # 1. Plaintext thinking + raw signature intact
        self.assertEqual(thinking_rows[0]["text"], raw_plaintext)
        self.assertEqual(
            validate_opaque_blob_preservation(
                {"signature": raw_sig_a},
                thinking_rows[0]["content_json"],
            ),
            [],
        )

        # 2. Signed-only empty thinking block retains 100% raw signature bytes
        self.assertEqual(thinking_rows[1]["text"], "")
        self.assertEqual(
            validate_opaque_blob_preservation(
                {"signature": raw_sig_b},
                thinking_rows[1]["content_json"],
            ),
            [],
        )

        # 3. Redacted thinking block retains 100% raw data bytes
        self.assertEqual(
            validate_opaque_blob_preservation(
                {"data": raw_redacted},
                thinking_rows[2]["content_json"],
            ),
            [],
        )

        # 4. Unknown record preserved verbatim as meta
        meta_rows = [r for r in emitted if r["kind"] == "meta"]
        self.assertEqual(len(meta_rows), 1)
        self.assertEqual(meta_rows[0]["content_json"]["payload"]["partial_tokens"], 42)

    def test_live_corpus_engine_preserves_large_traces_system_meta_and_opaque_blobs(self) -> None:
        large_thinking = ("Reasoning step detail αβγ. " * 10_000) + "FINAL_UNTRUNCATED_SENTINEL_999"
        self.assertGreater(len(large_thinking), 260_000)
        raw_encrypted = "gAAAAABn" + ("EncByte0123456789abcdef" * 40) + "=="
        raw_signature = "EqoBCkYIAxgC" + ("SigByte9876543210fedcba" * 24) + "=="

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            db_path = tmp_path / "golden_corpus.duckdb"
            notes_path = tmp_path / "notes.sqlite"

            con = duckdb.connect(str(db_path))
            try:
                con.execute(
                    """
                    CREATE TABLE sessions (
                        product VARCHAR, session_id VARCHAR, title VARCHAR, account VARCHAR,
                        host VARCHAR, client VARCHAR, is_subagent BOOLEAN, parent_session_id VARCHAR,
                        cwd VARCHAR, first_ts TIMESTAMPTZ, last_ts TIMESTAMPTZ, events BIGINT,
                        darrell_prompts BIGINT, models VARCHAR[], lake_path VARCHAR
                    );
                    CREATE TABLE events (
                        event_id VARCHAR, product VARCHAR, client VARCHAR, account VARCHAR,
                        host VARCHAR, session_id VARCHAR, session_title VARCHAR,
                        parent_session_id VARCHAR, is_subagent BOOLEAN, seq INTEGER,
                        native_id VARCHAR, parent_native_id VARCHAR, on_main_path BOOLEAN,
                        ts_utc TIMESTAMPTZ, role VARCHAR, kind VARCHAR, model VARCHAR,
                        text VARCHAR, content_json VARCHAR, attachments VARCHAR,
                        source_flags VARCHAR, cwd VARCHAR, git_branch VARCHAR,
                        lake_path VARCHAR, locator VARCHAR
                    );
                    CREATE TABLE human_decisions (
                        event_id VARCHAR, author VARCHAR, signal VARCHAR, modality VARCHAR,
                        via VARCHAR, rule VARCHAR, copy_of VARCHAR, text_typed VARCHAR,
                        pasted_text VARCHAR, removed_spans VARCHAR
                    );
                    CREATE TABLE human_messages (
                        human_id VARCHAR, is_canonical BOOLEAN, turn_index INTEGER,
                        has_secret BOOLEAN, context_has_secret BOOLEAN, pii_kinds VARCHAR[],
                        model_before VARCHAR, model_after VARCHAR, tool_calls_after INTEGER,
                        assistant_messages_after INTEGER, reply_final_text VARCHAR,
                        attached_text VARCHAR, chars BIGINT
                    );
                    CREATE TABLE secret_flags (event_id VARCHAR, secret_kind VARCHAR);
                    """
                )
                con.execute(
                    """
                    INSERT INTO sessions VALUES (
                        'codex', 'sess-golden-01', 'Golden Fidelity Session', 'darrell',
                        'mac', 'cli', FALSE, NULL, '/tmp/example/projects/active/corpus-warehouse',
                        TIMESTAMPTZ '2026-12-11 19:00:00+00', TIMESTAMPTZ '2026-12-11 19:05:00+00',
                        5, 1, ['gpt-6.3-astra', 'claude-opus-5-5'], 'raw/20261211/macLive/golden.jsonl'
                    )
                    """
                )
                rows = [
                    (
                        "ev-sys-1", "codex", "cli", "darrell", "mac", "sess-golden-01",
                        "Golden Fidelity Session", None, False, 1, "n-1", None, True,
                        "2026-12-11 19:00:00+00", "system", "system_prompt", "",
                        "Full system instructions verbatim.", '{"type":"system_prompt"}',
                        None, '{"tier":1}', "/repo", "main", "raw/20261211/golden.jsonl", "line:1",
                    ),
                    (
                        "ev-meta-2", "codex", "cli", "darrell", "mac", "sess-golden-01",
                        "Golden Fidelity Session", None, False, 2, "n-2", "n-1", True,
                        "2026-12-11 19:00:01+00", "meta", "meta", "",
                        "", '{"type":"partial_stream_meta","deltas":7}',
                        None, '{"tier":2}', "/repo", "main", "raw/20261211/golden.jsonl", "line:2",
                    ),
                    (
                        "ev-think-large-3", "codex", "cli", "darrell", "mac", "sess-golden-01",
                        "Golden Fidelity Session", None, False, 3, "n-3", "n-2", True,
                        "2026-12-11 19:00:02+00", "assistant", "thinking", "gpt-6.3-astra",
                        large_thinking, None,
                        None, '{"tier":2}', "/repo", "main", "raw/20261211/golden.jsonl", "line:3",
                    ),
                    (
                        "ev-opaque-codex-4", "codex", "cli", "darrell", "mac", "sess-golden-01",
                        "Golden Fidelity Session", None, False, 4, "n-4", "n-3", True,
                        "2026-12-11 19:00:03+00", "assistant", "thinking", "gpt-6.3-astra",
                        "", json.dumps({"type": "reasoning", "encrypted_content": raw_encrypted}),
                        None, '{"encrypted":true,"tier":4}', "/repo", "main",
                        "raw/20261211/golden.jsonl", "line:4",
                    ),
                    (
                        "ev-opaque-claude-5", "codex", "cli", "darrell", "mac", "sess-golden-01",
                        "Golden Fidelity Session", None, False, 5, "n-5", "n-4", True,
                        "2026-12-11 19:00:04+00", "assistant", "thinking", "claude-opus-5-5",
                        "", json.dumps({"type": "thinking", "thinking": "", "signature": raw_signature}),
                        None, '{"signed":true,"tier":4}', "/repo", "main",
                        "raw/20261211/golden.jsonl", "line:5",
                    ),
                ]
                con.executemany(
                    "INSERT INTO events VALUES (" + ",".join(["?"] * 25) + ")",
                    rows,
                )
            finally:
                con.close()

            engine = inspector_server.CorpusEngine(
                db_path=db_path,
                labels_dir=tmp_path / "labels",
                benchmark_dir=tmp_path / "benchmark",
                notes_db=notes_path,
            )
            try:
                session_res = engine.get_session("codex", "sess-golden-01", {})
                by_id = {e["eventId"]: e for e in session_res["events"]}
                self.assertEqual(set(by_id.keys()), {r[0] for r in rows})
                self.assertEqual(by_id["ev-sys-1"]["text"], "Full system instructions verbatim.")
                self.assertEqual(by_id["ev-meta-2"]["contentJson"]["deltas"], 7)

                # Inline slice flags >250k trace transparently without losing true textChars
                self.assertTrue(by_id["ev-think-large-3"]["textTruncated"])
                self.assertEqual(by_id["ev-think-large-3"]["textChars"], len(large_thinking))

                # /api/event returns 100% untruncated text verbatim
                detail_large = engine.get_event_detail("ev-think-large-3")
                self.assertEqual(detail_large["event"]["text"], large_thinking)
                self.assertTrue(
                    detail_large["event"]["text"].endswith("FINAL_UNTRUNCATED_SENTINEL_999")
                )

                # Raw encrypted_content & signature survive get_session + get_event_detail verbatim
                self.assertEqual(
                    validate_opaque_blob_preservation(
                        {"encrypted_content": raw_encrypted},
                        by_id["ev-opaque-codex-4"]["contentJson"],
                    ),
                    [],
                )
                detail_codex = engine.get_event_detail("ev-opaque-codex-4")
                self.assertEqual(
                    validate_opaque_blob_preservation(
                        {"encrypted_content": raw_encrypted},
                        detail_codex["event"]["contentJson"],
                    ),
                    [],
                )
                detail_claude = engine.get_event_detail("ev-opaque-claude-5")
                self.assertEqual(
                    validate_opaque_blob_preservation(
                        {"signature": raw_signature},
                        detail_claude["event"]["contentJson"],
                    ),
                    [],
                )
            finally:
                engine._ro_con.close()

    def test_four_tier_golden_canary_streaming_zst_and_immutable_raw_blobs(self) -> None:
        # Tier 1 + Tier 2: partial streaming deltas captured before an interrupted turn
        tier1_request = {
            "endpoint": "http://127.0.0.1:8421/v1/messages",
            "system": "Preserve every partial thinking delta and tool schema.",
            "tools": [{"name": "read_file", "input_schema": {"type": "object"}}],
        }
        stream_deltas = [
            {"type": "content_block_delta", "index": 0, "delta": {"type": "thinking_delta", "thinking": "Checking line 823 "}},
            {"type": "content_block_delta", "index": 0, "delta": {"type": "thinking_delta", "thinking": "before timeout abort."}},
            {"type": "content_block_delta", "index": 0, "delta": {"type": "signature_delta", "signature": "SigPart1_SigPart2=="}},
        ]
        reassembled_thinking = "".join(
            d["delta"].get("thinking", "") for d in stream_deltas
        )
        reassembled_sig = "".join(
            d["delta"].get("signature", "") for d in stream_deltas
        )
        self.assertEqual(reassembled_thinking, "Checking line 823 before timeout abort.")
        self.assertEqual(reassembled_sig, "SigPart1_SigPart2==")

        # Tier 3 + Tier 4: compressed .jsonl.zst byte-offset tail + read-only SHA-256 raw blob vault
        opaque_codex = {
            "type": "response_item",
            "payload": {
                "type": "reasoning",
                "id": "rs_canary_001",
                "summary": [{"type": "summary_text", "text": "Canary summary text"}],
                "encrypted_content": "gAAAAABnCanary" + ("0123456789abcdef" * 32),
            },
        }
        opaque_anthropic = {
            "type": "assistant",
            "message": {
                "role": "assistant",
                "content": [
                    {
                        "type": "thinking",
                        "thinking": reassembled_thinking,
                        "signature": reassembled_sig,
                    }
                ],
            },
        }
        golden_lines = [
            json.dumps(tier1_request, separators=(",", ":")),
            *[json.dumps(d, separators=(",", ":")) for d in stream_deltas],
            json.dumps(opaque_codex, separators=(",", ":")),
            json.dumps(opaque_anthropic, separators=(",", ":")),
        ]
        golden_raw_bytes = ("\n".join(golden_lines) + "\n").encode("utf-8")
        expected_digest = sha256_bytes(golden_raw_bytes)

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            # Tier 3: Zstandard compressed stream round-trip + incremental byte-offset tailing
            zst_path = tmp_path / "canary_rollout.jsonl.zst"
            cctx = zstd.ZstdCompressor(level=3)
            zst_path.write_bytes(cctx.compress(golden_raw_bytes))

            dctx = zstd.ZstdDecompressor()
            with zst_path.open("rb") as fh, dctx.stream_reader(fh) as reader:
                decompressed = reader.read()
            self.assertEqual(sha256_bytes(decompressed), expected_digest)

            # Simulate incremental byte-offset cursor tailing across two chunks
            plain_path = tmp_path / "live_tail.jsonl"
            split_at = len(golden_raw_bytes) // 2
            plain_path.write_bytes(golden_raw_bytes[:split_at])
            buf = io.BytesIO()
            with plain_path.open("rb") as fh:
                chunk1 = fh.read()
                cursor = fh.tell()
                buf.write(chunk1)
            with plain_path.open("ab") as fh:
                fh.write(golden_raw_bytes[split_at:])
            with plain_path.open("rb") as fh:
                fh.seek(cursor)
                buf.write(fh.read())
            self.assertEqual(sha256_bytes(buf.getvalue()), expected_digest)

            # Tier 4: Write-once content-addressed blob sealed read-only (0444)
            blob_path = tmp_path / f"{expected_digest}.jsonl"
            blob_path.write_bytes(golden_raw_bytes)
            os.chmod(blob_path, 0o444)
            try:
                mode = stat.S_IMODE(blob_path.stat().st_mode)
                self.assertEqual(mode, 0o444)
                restored_lines = [json.loads(ln) for ln in blob_path.read_text(encoding="utf-8").splitlines()]
                self.assertEqual(restored_lines[0]["system"], tier1_request["system"])
                self.assertEqual(restored_lines[0]["tools"], tier1_request["tools"])
                self.assertEqual(
                    validate_opaque_blob_preservation(
                        opaque_codex["payload"],
                        restored_lines[-2]["payload"],
                    ),
                    [],
                )
                self.assertEqual(
                    validate_opaque_blob_preservation(
                        opaque_anthropic["message"]["content"][0],
                        restored_lines[-1]["message"]["content"][0],
                    ),
                    [],
                )
            finally:
                os.chmod(blob_path, 0o644)

    def test_production_codex_reader_preserves_encrypted_content_verbatim(self) -> None:
        raw_enc = "gAAAAABnProdCodexOpaque" + ("0123456789abcdefABCDEF" * 24) + "=="
        self.assertGreater(len(raw_enc), 256)
        raw_summary = "Verify live vs archive event ID parity before steering."

        with tempfile.TemporaryDirectory() as tmp:
            rollout_path = Path(tmp) / "rollout-2026-12-12T09-00-00-01a26b00-0000-7000-8000-000000000001.jsonl"
            lines = [
                json.dumps({
                    "timestamp": "2026-12-12T16:00:00Z",
                    "type": "session_meta",
                    "payload": {"id": "01a26b00-0000-7000-8000-000000000001", "cwd": "/repo"},
                }),
                json.dumps({
                    "timestamp": "2026-12-12T16:00:01Z",
                    "type": "turn_context",
                    "payload": {"model": "gpt-6.3-astra", "effort": "max", "summary": "detailed"},
                }),
                json.dumps({
                    "timestamp": "2026-12-12T16:00:02Z",
                    "type": "response_item",
                    "payload": {
                        "type": "reasoning",
                        "id": "rs_prod_codex_01",
                        "summary": [{"type": "summary_text", "text": raw_summary}],
                        "encrypted_content": raw_enc,
                    },
                }),
                json.dumps({
                    "timestamp": "2026-12-12T16:00:03Z",
                    "type": "response_item",
                    "payload": {
                        "type": "reasoning",
                        "id": "rs_prod_codex_02",
                        "summary": [],
                        "encrypted_content": raw_enc + "_second",
                    },
                }),
            ]
            rollout_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

            import collections as _collections

            class _MemoryEventWriter:
                def __init__(self) -> None:
                    self.rows: list[dict[str, object]] = []

                def add(self, **row: object) -> None:
                    self.rows.append(row)

            writer = _MemoryEventWriter()
            stats = _collections.Counter()
            info = {
                "sid": "01a26b00-0000-7000-8000-000000000001",
                "first_model": "gpt-6.3-astra",
                "meta0": {"id": "01a26b00-0000-7000-8000-000000000001", "cwd": "/repo"},
                "imported": None,
                "client": "cli",
                "host": "mac",
                "title": "codex-inv06-test",
                "parent": None,
                "is_subagent": False,
                "lake_path": "raw/test/codex.jsonl",
                "replayed": None,
                "fork_end": 0,
                "off_ranges": [],
                "copies": [],
                "state": None,
                "spawn_edge": None,
            }
            emitter = codex_reader.SessionEmitter(writer, info, stats)
            for idx, line in enumerate(rollout_path.read_text(encoding="utf-8").splitlines()):
                emitter.record(idx + 1, idx, json.loads(line))
            rows = writer.rows
            thinking_rows = [r for r in rows if r["kind"] == "thinking"]
            self.assertEqual(len(thinking_rows), 2)

            # Row 1: summary text AND 100% raw encrypted_content verbatim in content_json
            self.assertEqual(thinking_rows[0]["text"], raw_summary)
            cj0 = json.loads(str(thinking_rows[0]["content_json"]))
            self.assertEqual(
                validate_opaque_blob_preservation({"encrypted_content": raw_enc}, cj0),
                [],
            )
            fl0 = json.loads(str(thinking_rows[0]["source_flags"]))
            self.assertEqual(fl0["encrypted_sha256"], sha256_text(raw_enc))

            # Row 2: empty summary still preserves 100% raw encrypted_content verbatim
            cj1 = json.loads(str(thinking_rows[1]["content_json"]))
            self.assertEqual(
                validate_opaque_blob_preservation({"encrypted_content": raw_enc + "_second"}, cj1),
                [],
            )

    def test_production_codex_reader_preserves_encrypted_tool_calls_and_metadata_verbatim(self) -> None:
        raw_fc_enc = "gAAAAABnProdCodexFuncCall" + ("abcdef0123456789ABCDEF" * 18) + "=="
        raw_ct_enc = "gAAAAABnProdCodexCustomTool" + ("9876543210fedcbaFEDCBA" * 18) + "=="
        big_meta = {"mcp_attribution": {"server": "context7", "payload": "x" * 620}}
        big_item_meta = [{"kind": "user.text", "trace": "y" * 780}]

        import collections as _collections

        class _MemoryEventWriter:
            def __init__(self) -> None:
                self.rows: list[dict[str, object]] = []

            def add(self, **row: object) -> None:
                self.rows.append(row)

        records = [
            {
                "timestamp": "2026-12-12T16:10:00Z",
                "type": "session_meta",
                "payload": {"id": "01a26b00-0000-7000-8000-000000000002", "cwd": "/repo"},
            },
            {
                "timestamp": "2026-12-12T16:10:01Z",
                "type": "turn_context",
                "payload": {"model": "gpt-6.3-astra", "effort": "ultra", "summary": "detailed"},
            },
            {
                "timestamp": "2026-12-12T16:10:02Z",
                "type": "response_item",
                "metadata": big_meta,
                "payload": {
                    "type": "function_call",
                    "call_id": "call_enc_spawn_1",
                    "name": "spawn_agent",
                    "arguments": "{\"agent_type\":\"explorer\"}",
                    "encrypted_content": raw_fc_enc,
                    "internal_chat_message_metadata_passthrough": {
                        "turn_id": "turn-1",
                        "content_item_metadata": big_item_meta,
                    },
                },
            },
            {
                "timestamp": "2026-12-12T16:10:03Z",
                "type": "response_item",
                "payload": {
                    "type": "custom_tool_call",
                    "call_id": "call_enc_exec_2",
                    "name": "exec",
                    "input": "git status --short",
                    "encrypted_content": raw_ct_enc,
                },
            },
        ]

        writer = _MemoryEventWriter()
        stats = _collections.Counter()
        info = {
            "sid": "01a26b00-0000-7000-8000-000000000002",
            "first_model": "gpt-6.3-astra",
            "meta0": {"id": "01a26b00-0000-7000-8000-000000000002", "cwd": "/repo"},
            "imported": None,
            "client": "cli",
            "host": "mac",
            "title": "codex-tool-inv06-test",
            "parent": None,
            "is_subagent": False,
            "lake_path": "raw/test/codex_tools.jsonl",
            "replayed": None,
            "fork_end": 0,
            "off_ranges": [],
            "copies": [],
            "state": None,
            "spawn_edge": None,
        }
        emitter = codex_reader.SessionEmitter(writer, info, stats)
        for idx, rec in enumerate(records):
            emitter.record(idx + 1, idx, rec)

        tool_rows = [r for r in writer.rows if r["kind"] == "tool_call"]
        self.assertEqual(len(tool_rows), 2)

        # function_call encrypted_content preserved verbatim + no omitted_chars metadata stubs
        self.assertIsNotNone(tool_rows[0]["content_json"])
        fc_cj = json.loads(str(tool_rows[0]["content_json"]))
        self.assertEqual(
            validate_opaque_blob_preservation({"encrypted_content": raw_fc_enc}, fc_cj),
            [],
        )
        fc_fl = json.loads(str(tool_rows[0]["source_flags"]))
        self.assertTrue(fc_fl.get("encrypted"))
        self.assertEqual(fc_fl.get("encrypted_chars"), len(raw_fc_enc))
        self.assertEqual(fc_fl.get("encrypted_sha256"), sha256_text(raw_fc_enc))
        self.assertNotIn("omitted_chars", str(tool_rows[0]["source_flags"]))

        # custom_tool_call encrypted_content preserved verbatim
        self.assertIsNotNone(tool_rows[1]["content_json"])
        ct_cj = json.loads(str(tool_rows[1]["content_json"]))
        self.assertEqual(
            validate_opaque_blob_preservation({"encrypted_content": raw_ct_enc}, ct_cj),
            [],
        )
        ct_fl = json.loads(str(tool_rows[1]["source_flags"]))
        self.assertTrue(ct_fl.get("encrypted"))
        self.assertEqual(ct_fl.get("encrypted_sha256"), sha256_text(raw_ct_enc))

    def test_sealed_snapshot_preferred_over_live_tie_in_readers(self) -> None:
        import antigravity as ag_reader
        import geminiCli as gemini_reader
        import grokCli as grok_reader

        # 1. Antigravity: equal size -> sealed lake snapshot wins over live ~/.gemini path
        live_ag = {
            "brain_id": "aaa",
            "is_full": True,
            "t_size": 5000,
            "is_sealed": False,
            "has_swarm": False,
            "has_parent": False,
            "transcript_path": Path("/tmp/example/.gemini/antigravity-cli/brain/aaa/transcript_full.jsonl"),
        }
        sealed_ag = {
            "brain_id": "aaa",
            "is_full": True,
            "t_size": 5000,
            "is_sealed": True,
            "has_swarm": False,
            "has_parent": False,
            "transcript_path": Path("/tmp/example/data/aiCorpus/lake/raw/20261212/macLive/antigravityBrain/aaa/transcript_full.jsonl"),
        }
        self.assertEqual(
            ag_reader.select_winning_antigravity_candidate([live_ag, sealed_ag])["is_sealed"],
            True,
        )
        # Strictly larger live copy still wins so zero new bytes are missed
        live_ag_bigger = dict(live_ag, t_size=5001)
        self.assertEqual(
            ag_reader.select_winning_antigravity_candidate([sealed_ag, live_ag_bigger])["is_sealed"],
            False,
        )

        # 2. Gemini CLI: ASCII '.' < 'd' must NOT let ~/.gemini beat ~/data/aiCorpus/lake/raw on ties
        sealed_gem = (40, 0, "/tmp/example/data/aiCorpus/lake/raw/20261212/macLive/geminiTmp/p/chats/s.jsonl")
        live_gem = (40, 1, "/tmp/example/.gemini/tmp/p/chats/s.jsonl")
        self.assertEqual(
            gemini_reader.select_winning_copy([live_gem, sealed_gem])[2],
            sealed_gem[2],
        )
        live_gem_bigger = (41, 1, "/tmp/example/.gemini/tmp/p/chats/s.jsonl")
        self.assertEqual(
            gemini_reader.select_winning_copy([sealed_gem, live_gem_bigger])[2],
            live_gem_bigger[2],
        )

        # 3. Grok CLI: ASCII '.' < 'd' must NOT let ~/.grok beat ~/data/aiCorpus/lake/raw on ties
        sealed_grok = (9000, 0, "/tmp/example/data/aiCorpus/lake/raw/20261212/macLive/grokSessions/c/s")
        live_grok = (9000, 1, "/tmp/example/.grok/sessions/c/s")
        self.assertEqual(
            grok_reader.select_winning_copy([live_grok, sealed_grok])[2],
            sealed_grok[2],
        )
        live_grok_bigger = (9001, 1, "/tmp/example/.grok/sessions/c/s")
        self.assertEqual(
            grok_reader.select_winning_copy([sealed_grok, live_grok_bigger])[2],
            live_grok_bigger[2],
        )

    def test_grok_reader_preserves_unflushed_stream_thought_chunks(self) -> None:
        import grokCli as grok_reader

        updates = [
            (1, {"params": {"update": {"sessionUpdate": "agent_thought_chunk", "content": {"text": "Flushed "}}, "_meta": {"agentTimestampMs": 1700000001000}}}),
            (2, {"params": {"update": {"sessionUpdate": "agent_thought_chunk", "content": {"text": "thought."}}, "_meta": {"agentTimestampMs": 1700000001500}}}),
            (3, {"params": {"update": {"sessionUpdate": "agent_message_chunk", "content": {"text": "Hi"}}}}),
            (4, {"params": {"update": {"sessionUpdate": "agent_thought_chunk", "content": {"text": "Interrupted "}}, "_meta": {"agentTimestampMs": 1700000002000}}}),
            (5, {"params": {"update": {"sessionUpdate": "agent_thought_chunk", "content": {"text": "reasoning block."}}, "_meta": {"agentTimestampMs": 1700000002500}}}),
        ]
        missing = grok_reader.extract_unflushed_stream_thoughts(updates, ["Flushed thought."])
        self.assertEqual(len(missing), 1)
        self.assertEqual(missing[0]["text"], "Interrupted reasoning block.")
        self.assertEqual(missing[0]["start_line"], 4)
        self.assertEqual(missing[0]["end_line"], 5)

    def test_invariants_manifest_protects_all_readers_and_codex_config(self) -> None:
        manifest = load_manifest(MANIFEST_PATH)
        protected = set(manifest.get("protectedPaths") or [])
        for rel in (
            "v2/readers/antigravity.py",
            "v2/readers/geminiCli.py",
            "v2/readers/grokCli.py",
            "v2/readers/claudeCodeHistory.py",
            "v2/readers/opencodeTranscripts.py",
        ):
            self.assertIn(rel, protected)
        cross = set(manifest.get("crossRepoProtectedPaths") or [])
        owner_home = "~" if manifest.get("policyOwner") == OSS_POLICY_OWNER else str(Path.home())
        self.assertIn(f"{owner_home}/.codex/config.toml", cross)


class NegativeRegressionDetectionTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.manifest = load_manifest(MANIFEST_PATH)
        cls.server_src = SERVER_PATH.read_text(encoding="utf-8")
        cls.reconstructor_src = RECONSTRUCTOR_PATH.read_text(encoding="utf-8")
        cls.drawer_src = SPECIMEN_DRAWER_PATH.read_text(encoding="utf-8")

    def test_rejects_hiding_system_by_default(self) -> None:
        mutated = self.reconstructor_src.replace(
            "const [showSystem, setShowSystem] = useState(true);",
            "const [showSystem, setShowSystem] = useState(false);",
            1,
        )
        self.assertNotEqual(mutated, self.reconstructor_src)
        errors = validate_session_reconstructor_source(mutated, self.manifest)
        self.assertTrue(
            any("[INV-02]" in e and "showSystem" in e for e in errors),
            f"Expected INV-02 failure for showSystem=false, got: {errors}",
        )

    def test_rejects_hiding_meta_thinking_tools_or_collapsing_bursts(self) -> None:
        for state_name, setter in (
            ("showMeta", "setShowMeta"),
            ("showThinking", "setShowThinking"),
            ("showTools", "setShowTools"),
        ):
            mutated = self.reconstructor_src.replace(
                f"const [{state_name}, {setter}] = useState(true);",
                f"const [{state_name}, {setter}] = useState(false);",
                1,
            )
            errors = validate_session_reconstructor_source(mutated, self.manifest)
            self.assertTrue(
                any("[INV-02]" in e and state_name in e for e in errors),
                f"Expected INV-02 failure for {state_name}=false, got: {errors}",
            )

        mutated_bursts = self.reconstructor_src.replace(
            "const [groupBursts, setGroupBursts] = useState(false);",
            "const [groupBursts, setGroupBursts] = useState(true);",
            1,
        )
        errors = validate_session_reconstructor_source(mutated_bursts, self.manifest)
        self.assertTrue(
            any("[INV-02]" in e and "groupBursts" in e for e in errors),
            f"Expected INV-02 failure for groupBursts=true, got: {errors}",
        )

    def test_rejects_lowered_truncation_caps_or_detail_slicing(self) -> None:
        mutated_text_cap = self.server_src.replace(
            "INLINE_TEXT_CAP = 250_000",
            "INLINE_TEXT_CAP = 32_000",
            1,
        )
        errors = validate_inspector_server_source(mutated_text_cap, self.manifest)
        self.assertTrue(
            any("[INV-02]" in e and "INLINE_TEXT_CAP" in e for e in errors),
            f"Expected INV-02 failure for lowered INLINE_TEXT_CAP, got: {errors}",
        )

        mutated_json_cap = self.server_src.replace(
            "INLINE_JSON_CAP = 250_000",
            "INLINE_JSON_CAP = 16_000",
            1,
        )
        errors = validate_inspector_server_source(mutated_json_cap, self.manifest)
        self.assertTrue(
            any("[INV-02]" in e and "INLINE_JSON_CAP" in e for e in errors),
            f"Expected INV-02 failure for lowered INLINE_JSON_CAP, got: {errors}",
        )

        mutated_detail = self.server_src.replace(
            '"text": r[17] or "",',
            '"text": (r[17] or "")[:4000],',
            1,
        )
        errors = validate_inspector_server_source(mutated_detail, self.manifest)
        self.assertTrue(
            any("[INV-02]" in e and "get_event_detail" in e for e in errors),
            f"Expected INV-02 failure for truncated get_event_detail, got: {errors}",
        )

        mutated_drawer = self.drawer_src.replace(
            '<details className="spec-section" open>\n                    <summary className="spec-title" style={{ cursor: "pointer" }}>\n                      content_json payload',
            '<details className="spec-section">\n                    <summary className="spec-title" style={{ cursor: "pointer" }}>\n                      content_json payload',
            1,
        )
        self.assertNotEqual(mutated_drawer, self.drawer_src)
        errors = validate_specimen_drawer_source(mutated_drawer, self.manifest)
        self.assertTrue(
            any("[INV-02]" in e and "content_json payload" in e for e in errors),
            f"Expected INV-02 failure for collapsed content_json payload, got: {errors}",
        )

    def test_rejects_stripping_opaque_blobs_to_length_or_placeholder(self) -> None:
        raw_codex = {"type": "reasoning", "encrypted_content": "gAAAAABnRealRawBlobPayload999=="}
        stripped_length_only = {"type": "reasoning", "encrypted_chars": len(raw_codex["encrypted_content"])}
        errors = validate_opaque_blob_preservation(raw_codex, stripped_length_only)
        self.assertTrue(
            any("[INV-06]" in e and "encrypted_content" in e for e in errors),
            f"Expected INV-06 failure for length-only stripping, got: {errors}",
        )

        raw_claude = {"type": "thinking", "thinking": "", "signature": "EqoBCkYIAxgCIkBRealSig=="}
        stripped_placeholder = {"type": "thinking", "thinking": "", "signature": "[redacted]"}
        errors = validate_opaque_blob_preservation(raw_claude, stripped_placeholder)
        self.assertTrue(
            any("[INV-06]" in e and "signature" in e for e in errors),
            f"Expected INV-06 failure for placeholder signature, got: {errors}",
        )

        mutated_server = self.server_src + '\n# regression: {k: v for k, v in rec.items() if k != "encrypted_content"}\n'
        errors = validate_inspector_server_source(mutated_server, self.manifest)
        self.assertTrue(
            any("[INV-06]" in e for e in errors),
            f"Expected INV-06 failure for server encrypted_content stripping, got: {errors}",
        )

    def test_rejects_forbidden_phrases_across_codebase(self) -> None:
        phrases = self.manifest["forbiddenPhrases"]
        self.assertGreaterEqual(len(phrases), 5)
        for phrase in phrases:
            mutated_server = self.server_src + f"\n# policy note: avoid {phrase} here\n"
            errors = validate_inspector_server_source(mutated_server, self.manifest)
            self.assertTrue(
                any("[FORBIDDEN-PHRASE]" in e for e in errors),
                f"Expected FORBIDDEN-PHRASE failure for {phrase!r}, got: {errors}",
            )

            mutated_ui = self.reconstructor_src + f"\n// label: {phrase}\n"
            errors = validate_session_reconstructor_source(mutated_ui, self.manifest)
            self.assertTrue(
                any("[FORBIDDEN-PHRASE]" in e for e in errors),
                f"Expected FORBIDDEN-PHRASE failure in UI for {phrase!r}, got: {errors}",
            )

    def test_rejects_manifest_weakening_for_every_invariant(self) -> None:
        # INV-01: disabling Tier 1 or removing a capture flag
        m1 = copy.deepcopy(self.manifest)
        m1["invariants"][0]["tiers"][0]["enabled"] = False
        self.assertTrue(any("[INV-01]" in e for e in validate_manifest(m1, REPO_ROOT)))

        m1_flag = copy.deepcopy(self.manifest)
        m1_flag["requiredCaptureFlags"] = [
            f for f in m1_flag["requiredCaptureFlags"] if f["flag"] != "--include-partial-messages"
        ]
        self.assertTrue(any("[INV-01]" in e for e in validate_manifest(m1_flag, REPO_ROOT)))

        # INV-03: disabling local board trace anchors
        m3 = copy.deepcopy(self.manifest)
        m3["invariants"][2]["rules"]["defaultEnabledOnLocalBoard"] = False
        self.assertTrue(any("[INV-03]" in e for e in validate_manifest(m3, REPO_ROOT)))

        # INV-04: adding blanket default trace exclusion for local personal training
        m4 = copy.deepcopy(self.manifest)
        m4["invariants"][3]["rules"]["localPersonalTracesEligibleByDefault"] = False
        self.assertTrue(any("[INV-04]" in e for e in validate_manifest(m4, REPO_ROOT)))

        # INV-05: disabling remote cloudSafe RLVR
        m5 = copy.deepcopy(self.manifest)
        m5["invariants"][4]["rules"]["remoteCloudSafeRlvrEnabled"] = False
        self.assertTrue(any("[INV-05]" in e for e in validate_manifest(m5, REPO_ROOT)))

        # INV-06: allowing length-only stripping of opaque blobs
        m6 = copy.deepcopy(self.manifest)
        m6["invariants"][5]["rules"]["forbidLengthOnlyStripping"] = False
        self.assertTrue(any("[INV-06]" in e for e in validate_manifest(m6, REPO_ROOT)))

    def test_rejects_tampered_integrity_ledger(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bad_ledger = Path(tmp) / "badLedger.jsonl"
            bad_ledger.write_text(
                json.dumps(
                    {
                        "entry_id": "mil-fake",
                        "provider": "example-provider",
                        "model": "example-model",
                        "session_id": "wrong-session",
                        "caught_cuts_count": 0,
                        "caught_cuts": [],
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            errors = validate_integrity_ledger(bad_ledger, expected_session_id=SYNTHETIC_SESSION_ID)
            self.assertTrue(any("[LEDGER]" in e for e in errors), f"Expected ledger failure, got: {errors}")

    def test_archive_integrity_blocks_retroactive_edits_reencryption_and_manifest_tamper(self) -> None:
        lake_mod_dir = str(REPO_ROOT / "v2" / "lake")
        if lake_mod_dir not in sys.path:
            sys.path.insert(0, lake_mod_dir)
        import verifyArchiveIntegrity as vai

        with tempfile.TemporaryDirectory() as tmp:
            lake = Path(tmp) / "lake"
            snap = "20261213_sealtest"
            snap_dir = lake / "raw" / snap / "macLive" / "claudeProjects" / "demo"
            snap_dir.mkdir(parents=True)
            trace_file = snap_dir / "sess1.jsonl"
            orig_payload = json.dumps(
                {
                    "type": "assistant",
                    "thinkingDisplay": "summarized",
                    "message": {
                        "content": [
                            {"type": "thinking", "thinking": "Internal reasoning.", "signature": "CAQS_ORIG_BLOB_0001"},
                        ]
                    },
                }
            ) + "\n"
            trace_file.write_text(orig_payload, encoding="utf-8")

            manifest_dir = lake / "manifest"
            manifest_dir.mkdir(parents=True)
            rel_lake = f"raw/{snap}/macLive/claudeProjects/demo/sess1.jsonl"
            files_manifest = manifest_dir / f"files{snap}.jsonl"
            files_manifest.write_text(
                json.dumps(
                    {
                        "snapshot": snap,
                        "lakePath": rel_lake,
                        "group": "macLive",
                        "source": "claudeProjects",
                        "bytes": trace_file.stat().st_size,
                        "sha256": vai.sha256_file(trace_file),
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            snap_manifest = lake / "raw" / snap / "manifest.json"
            snap_manifest.write_text(json.dumps({"snapshot": snap, "filesCount": 1}) + "\n", encoding="utf-8")
            (manifest_dir / "SHA256SUMS").write_text(
                f"{vai.sha256_file(files_manifest)}  {files_manifest.name}\n",
                encoding="utf-8",
            )
            vai.append_seal_chain_entry(lake, snap)

            # Seal read-only (0444 files, 0555 dirs)
            for root_p, dirs, files in os.walk(lake / "raw" / snap, topdown=False):
                for fn in files:
                    os.chmod(Path(root_p) / fn, 0o444)
                os.chmod(root_p, 0o555)
            os.chmod(files_manifest, 0o444)

            # 1. Baseline sealed archive passes full verification cleanly
            ok_rep = vai.verify_archive(lake, mode="full")
            self.assertTrue(ok_rep["ok"], f"Clean sealed archive failed: {ok_rep['violations']}")
            self.assertEqual(ok_rep["filesVerifiedOk"], 1)
            self.assertEqual(ok_rep["sealChainLinks"], 1)

            # 2. Same-length retroactive re-encryption of opaque signature blob MUST fail with [ARCHIVE-TAMPER]
            os.chmod(snap_dir, 0o755)
            os.chmod(trace_file, 0o644)
            reencrypted = orig_payload.replace("CAQS_ORIG_BLOB_0001", "CAQS_FAKE_BLOB_9999")
            self.assertEqual(len(reencrypted), len(orig_payload))
            trace_file.write_text(reencrypted, encoding="utf-8")
            os.chmod(trace_file, 0o444)
            os.chmod(snap_dir, 0o555)

            reenc_rep = vai.verify_archive(lake, mode="full")
            self.assertFalse(reenc_rep["ok"])
            self.assertTrue(
                any("[ARCHIVE-TAMPER]" in v and "SHA-256 mismatch" in v for v in reenc_rep["violations"]),
                f"Expected SHA-256 tamper failure on same-length re-encryption, got: {reenc_rep['violations']}",
            )

            # Restore original bytes; test writable sealed file detection ([ARCHIVE-WRITABLE])
            os.chmod(snap_dir, 0o755)
            os.chmod(trace_file, 0o644)
            trace_file.write_text(orig_payload, encoding="utf-8")
            os.chmod(snap_dir, 0o555)
            writable_rep = vai.verify_archive(lake, mode="full")
            self.assertFalse(writable_rep["ok"])
            self.assertTrue(any("[ARCHIVE-WRITABLE]" in v for v in writable_rep["violations"]))
            os.chmod(snap_dir, 0o755)
            os.chmod(trace_file, 0o444)

            # 3. Injecting an unlisted file inside sealed snapshot MUST fail with [ARCHIVE-UNTRACKED]
            injected = snap_dir / "injected.jsonl"
            injected.write_text("{}\n", encoding="utf-8")
            os.chmod(snap_dir, 0o555)
            inj_rep = vai.verify_archive(lake, mode="full")
            self.assertFalse(inj_rep["ok"])
            self.assertTrue(any("[ARCHIVE-UNTRACKED]" in v for v in inj_rep["violations"]))
            os.chmod(snap_dir, 0o755)
            injected.unlink()
            os.chmod(snap_dir, 0o555)

            # 4. Tampering with files manifest MUST fail with [MANIFEST-TAMPER]
            os.chmod(files_manifest, 0o644)
            files_manifest.write_text(files_manifest.read_text(encoding="utf-8") + "\n", encoding="utf-8")
            os.chmod(files_manifest, 0o444)
            man_rep = vai.verify_archive(lake, mode="manifests")
            self.assertFalse(man_rep["ok"])
            self.assertTrue(any("[MANIFEST-TAMPER]" in v for v in man_rep["violations"]))

            # Restore permissions so TemporaryDirectory cleanup succeeds cleanly
            for root_p, _, files in os.walk(lake, topdown=True):
                os.chmod(root_p, 0o755)
                for fn in files:
                    os.chmod(Path(root_p) / fn, 0o644)

    def test_all_reasoning_readers_and_capture_paths_preserve_hidden_and_visible_traces(self) -> None:
        import claudeAiExport as claude_ai_reader
        import claudeCodeCloud as claude_cloud_reader
        import chatgptExport as chatgpt_reader
        import teamupDecoder as teamup_dec
        import liveSessionsApi as live_api
        capture_dir = str(REPO_ROOT / "v2" / "capture")
        if capture_dir not in sys.path:
            sys.path.insert(0, capture_dir)
        import passthroughLogger as pt_logger

        # 1. claudeAiExport recovers hidden summaries[] when thinking == "" and preserves raw content_json
        txt, src = claude_ai_reader.thinking_block_text(
            {
                "type": "thinking",
                "thinking": "",
                "summaries": [{"summary": "Step A"}, {"summary": "Step B"}],
                "thinking_hidden": True,
            }
        )
        self.assertEqual(txt, "Step A\nStep B")
        self.assertEqual(src, "summaries")

        # 2. claudeCodeCloud maps both thinking and redacted_thinking to kind="thinking"
        self.assertEqual(claude_cloud_reader.BLOCK_KIND.get("thinking"), "thinking")
        self.assertEqual(claude_cloud_reader.BLOCK_KIND.get("redacted_thinking"), "thinking")

        # 3. chatgptExport preserves thoughts and reasoning_recap blocks verbatim
        t_text, _ = chatgpt_reader.content_text(
            {"content_type": "thoughts", "thoughts": [{"summary": "Plan", "content": "Check edge cases"}]}
        )
        self.assertIn("Check edge cases", t_text)
        self.assertEqual(chatgpt_reader.kind_of("assistant", "thoughts", "all"), "thinking")
        self.assertEqual(chatgpt_reader.kind_of("assistant", "reasoning_recap", "all"), "thinking")

        # 4. Tier 1 passthroughLogger extracts all opaque blob keys verbatim (encrypted_content, signature, thought_signature, redacted_thinking.data)
        blobs = pt_logger.extract_opaque_blobs(
            {
                "content": [
                    {"type": "thinking", "thinking": "Summary", "signature": "SIG_RAW_1"},
                    {"type": "redacted_thinking", "data": "REDACT_RAW_2"},
                ],
                "reasoning": {"encrypted_content": "ENC_RAW_3"},
                "thought_signature": "GEM_RAW_4",
            }
        )
        by_field = {b["field"]: b["value"] for b in blobs}
        self.assertEqual(by_field["signature"], "SIG_RAW_1")
        self.assertEqual(by_field["data"], "REDACT_RAW_2")
        self.assertEqual(by_field["encrypted_content"], "ENC_RAW_3")
        self.assertEqual(by_field["thought_signature"], "GEM_RAW_4")

        # 5. teamupDecoder & liveSessionsApi preserve opaque reasoning keys verbatim
        for req_key in ("encrypted_content", "signature", "thought_signature", "data"):
            self.assertIn(req_key, teamup_dec.OPAQUE_KEYS)
        self.assertIn("thinkingDisplay", claude_reader.REC_FLAGS)
        self.assertIn("thinkingDurationMs", claude_reader.REC_FLAGS)
        self.assertIn("effort", claude_reader.REC_FLAGS)
        self.assertIn("requestId", claude_reader.REC_FLAGS)
        self.assertTrue(hasattr(live_api, "tail_live_session"))

        # 6. invariants.json protects every reasoning reader, logger, and archive verifier
        protected = set(self.manifest.get("protectedPaths") or [])
        for rel in (
            "v2/readers/claudeAiExport.py",
            "v2/readers/chatgptExport.py",
            "v2/readers/claudeCodeCloud.py",
            "v2/readers/teamupDecoder.py",
            "v2/capture/passthroughLogger.py",
            "v2/inspector/liveSessionsApi.py",
            "v2/lake/verifyArchiveIntegrity.py",
        ):
            self.assertIn(rel, protected, f"Missing protectedPath in invariants.json: {rel}")

        # 7. ChatGPT-OAuth Codex pass-through upstream stays registered and checkpointReplay preserves verbatim reasoning
        self.assertEqual(
            pt_logger.DEFAULT_UPSTREAMS.get("chatgpt"),
            "https://chatgpt.com",
        )
        ckpt_src = (REPO_ROOT / "v2" / "studio" / "checkpointReplay.py").read_text(encoding="utf-8")
        self.assertIn('"reasoning": reasoning_txt', ckpt_src)
        self.assertIn('"output": output_txt', ckpt_src)
        self.assertIn('"rawResponse": resp.get("rawResponse")', ckpt_src)
        studio_src = (REPO_ROOT / "v2" / "studio" / "studioEngine.py").read_text(encoding="utf-8")
        self.assertIn('"track1LocalEligible":', studio_src)
        self.assertIn("x-codex-turn-state", pt_logger.SENSITIVE_HEADERS)
        bench_src = (REPO_ROOT / "v2" / "benchmark" / "prepareBenchmark.py").read_text(encoding="utf-8")
        self.assertIn('profile: str = "privateAllLabs"', bench_src)
        self.assertIn('if profile == "commercialClean" and anthropic_row:', bench_src)


if __name__ == "__main__":
    unittest.main()
