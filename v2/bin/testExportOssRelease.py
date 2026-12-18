"""Exercise the published files and invariant checks with an empty subscriber home."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile
import unittest

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(HERE))
import exportOssRelease as exporter


class ExportOssReleaseTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.out = Path(tmp.name) / "release"
        self.home = Path(tmp.name) / "home"
        self.home.mkdir()
        self.env = dict(os.environ, HOME=str(self.home), PYTHONDONTWRITEBYTECODE="1")
        self.original = (ROOT / "invariants.json").read_bytes()

    def test_export_and_clean_home_gate(self):
        result = exporter.export_release(ROOT, out_dir=self.out)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["secretHits"], [])
        self.assertEqual(result["personalPathHits"], [])
        self.assertEqual((ROOT / "invariants.json").read_bytes(), self.original)
        source = json.loads(self.original)
        manifest = json.loads((self.out / "invariants.json").read_text())
        for field in ("invariants", "protectedPaths", "requiredCaptureFlags",
                      "forbiddenPhrases", "neutralReplacements"):
            self.assertEqual(manifest[field], source[field])
        self.assertEqual(manifest["policyOwner"], "TenFour Insights OSS")
        self.assertEqual(manifest["ledgerPath"], "~/data/aiCorpus/curated/modelIntegrityLedger.jsonl")
        self.assertNotIn("sourceAudit", manifest)
        self.assertIn("~/.codex/config.toml", manifest["crossRepoProtectedPaths"])
        self.assertTrue(all(p.startswith("~/") for p in manifest["crossRepoProtectedPaths"]))
        files = [p for p in self.out.rglob("*") if p.is_file()]
        self.assertEqual(result["filesCount"], len(files))
        self.assertTrue(exporter.scan_release_files(self.out, files)["cleanOfSecrets"])
        source_home = Path(source["ledgerPath"]).parents[3]
        owner_session = source.get("sourceAudit", {}).get("sessionId")
        for path in files:
            raw = path.read_bytes()
            if source_home.is_absolute():
                self.assertNotIn(f"{source_home}/".encode(), raw, path)
            if owner_session:
                self.assertFalse(owner_session.encode() in raw, f"Owner session ID found in {path}")
            self.assertIsNone(exporter.PERSONAL_PATH_RE.search(raw.decode("utf-8", "ignore")), path)
        gate = [sys.executable, "-m", "unittest", "gates/test_traceIntegrityInvariants.py"]
        proc = subprocess.run(gate, cwd=self.out, env=self.env, capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        ledger = self.home / manifest["ledgerPath"].removeprefix("~/")
        self.assertFalse(ledger.exists())
        ledger.parent.mkdir(parents=True, exist_ok=True)
        subscriber = {
            "entry_id": "subscriber-entry", "session_id": "subscriber-session",
            "provider": "example-provider", "model": "subscriber-model", "violated_invariants": [],
            "caught_cuts_count": 0, "caught_cuts": [],
        }
        ledger.write_text(json.dumps(subscriber) + "\n")
        populated = subprocess.run(gate, cwd=self.out, env=self.env, capture_output=True, text=True)
        self.assertEqual(populated.returncode, 0, populated.stderr)
        check = [*gate[:-1], "gates.test_traceIntegrityInvariants.LiveRepoInvariantsTest."
                 "test_integrity_ledger_exists_and_contains_verified_seed"]
        for entry, reason in (("{}", "provider"), ("[]", "JSON object"), ("{", "invalid JSON"),
                              (json.dumps(dict(subscriber, note=manifest["forbiddenPhrases"][0])),
                               "FORBIDDEN-PHRASE")):
            with self.subTest(reason=reason):
                ledger.write_text(json.dumps(subscriber) + "\n" + entry + "\n")
                invalid = subprocess.run(check, cwd=self.out, env=self.env, capture_output=True, text=True)
                self.assertNotEqual(invalid.returncode, 0)
                self.assertIn(reason, invalid.stderr)

    def test_scanner_detects_linux_home_paths(self):
        path = self.home / "paths.txt"
        path.write_text("/home/" + "subscriber-42/files\n/home/example/files\n")
        scan = exporter.scan_release_files(self.home, [path])
        self.assertFalse(scan["cleanOfPersonalPaths"])
        self.assertEqual(scan["personalPathHits"], [{"file": "paths.txt", "line": 1}])

    def test_scanner_rejects_private_session_uuids_and_export_is_clean(self):
        probe = self.home / "uuids.txt"
        non_synthetic = "-".join(("a9f3c214", "8b10", "4d91", "9e22", "7c4a12345678"))
        probe.write_text(
            "synthetic=11111111-2222-3333-4444-555555555501\n"
            f"real={non_synthetic}\n"
        )
        scan = exporter.scan_release_files(self.home, [probe])
        self.assertFalse(scan["cleanOfPrivateIds"])
        self.assertEqual(len(scan["privateIdHits"]), 1)
        self.assertEqual(scan["privateIdHits"][0]["line"], 2)

        res = exporter.export_release(ROOT, out_dir=self.out)
        self.assertTrue(res["ok"], res)
        self.assertTrue(res["cleanOfPrivateIds"])
        self.assertEqual(res["privateIdHits"], [])
        for excluded in (
            "v2/readers/testTeamupDecoder.py",
            "v2/readers/testAntigravity.py",
            "v2/lake/verifyRestoreDrill.py",
        ):
            self.assertFalse((self.out / excluded).exists(), excluded)
        for p in self.out.rglob("*"):
            if not p.is_file():
                continue
            raw = p.read_bytes()
            if b"\x00" in raw[:4096]:
                continue
            for found in exporter.UUID_RE.findall(raw.decode("utf-8", "ignore")):
                self.assertTrue(exporter._is_synthetic_uuid(found), f"Non-synthetic UUID {found} in {p}")

    def test_archive_cannot_replace_an_existing_file(self):
        existing = self.out.parent / "existing.json"
        existing.write_bytes(self.original)
        with self.assertRaises(FileExistsError):
            exporter.export_release(ROOT, self.out, tarball=existing)
        self.assertEqual(existing.read_bytes(), self.original)
        self.assertFalse(self.out.exists())

    def test_cli_archive_matches_every_exported_file(self):
        archive = self.out.with_suffix(".tar.gz")
        proc = subprocess.run(
            [sys.executable, str(HERE / "exportOssRelease.py"), "--out", str(self.out),
             "--tarball", str(archive), "--json"],
            env=self.env, capture_output=True, text=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(json.loads(proc.stdout)["ok"])
        with tarfile.open(archive, "r:gz") as tf:
            names = {m.name for m in tf.getmembers() if m.isfile()}
            self.assertTrue({"LICENSE", "README.md", "SECURITY.md", "invariants.json"} <= names)
            self.assertEqual(names, {p.relative_to(self.out).as_posix() for p in self.out.rglob("*") if p.is_file()})
            for name in names:
                self.assertEqual(tf.extractfile(name).read(), (self.out / name).read_bytes(), name)
            self.assertEqual(json.load(tf.extractfile("invariants.json"))["policyOwner"], "TenFour Insights OSS")


if __name__ == "__main__":
    unittest.main()
