"""Tests for TCC permission_gap resilience in v2/lake/captureRaw.py."""
from __future__ import annotations

import errno
import json
import os
import sqlite3
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

LAKE_DIR = Path(__file__).resolve().parent
if str(LAKE_DIR) not in sys.path:
    sys.path.insert(0, str(LAKE_DIR))

import captureRaw  # noqa: E402


def _create_sqlite(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(path))
    try:
        con.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, body TEXT)")
        con.execute("INSERT INTO t VALUES (1, 'hello')")
        con.commit()
    finally:
        con.close()


class PartialCaptureTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.lake = self.home / "customLake"
        self.env = dict(os.environ, HOME=str(self.home), TF_LAKE_DIR=str(self.lake),
                        TF_V2_DIR=str(LAKE_DIR.parent), TF_PYTHON_BIN=sys.executable,
                        TF_LAKE_SEAL_UCHG="0")

    def run_cli(self, *argv):
        return subprocess.run(argv, env=self.env, text=True, capture_output=True)

    def history(self):
        path = self.home / ".claude/history.jsonl"
        path.parent.mkdir()
        path.write_text('{"display":"test"}\n')

    def test_partial_snapshot_is_opt_in_and_records_missing_source(self):
        self.history()
        for name, flags, expected in (("partial", ["--skip-missing"], 0), ("strict", [], 1)):
            with self.subTest(name=name):
                args = [sys.executable, captureRaw.__file__, *flags, name,
                        "macLive/claudeHistory.jsonl", "macLive/codexSessions"]
                dry = self.run_cli(*args, "--dry-run")
                self.assertEqual(dry.returncode, expected, dry.stderr)
                result = self.run_cli(*args)
                self.assertEqual(result.returncode, expected, result.stderr)
                self.assertIn("macLive/codexSessions", result.stdout)
                manifest = json.loads((self.lake / "raw" / name / "manifest.json").read_text())
                self.assertEqual(manifest["filesCount"], 1)
                self.assertEqual(manifest["missing"], ["macLive/codexSessions  (.codex/sessions)"])

    def test_skip_missing_requires_a_match(self):
        for flags in ([], ["--dry-run"]):
            result = self.run_cli(sys.executable, captureRaw.__file__, "--skip-missing",
                                  *flags, "empty", "macLive/codexSessions")
            self.assertEqual(result.returncode, 1)
            self.assertIn("macLive/codexSessions", result.stdout + result.stderr)
            self.assertFalse((self.lake / "raw/empty").exists())

    def test_skip_missing_keeps_permission_gaps_and_fails_on_inspection_errors(self):
        _create_sqlite(self.home / "Library/Application Support/Knowledge/knowledgeC.db")
        self.history()
        with (
            mock.patch.object(captureRaw, "HOME", str(self.home)),
            mock.patch.object(captureRaw, "LAKE", str(self.lake)),
            mock.patch.dict(os.environ, TF_LAKE_SEAL_UCHG="0"),
            mock.patch.object(captureRaw, "copy_sqlite", side_effect=PermissionError(errno.EPERM, "Denied")),
        ):
            captureRaw.main(["--skip-missing", "gap", "macTelemetry/knowledgeC.db", "macLive/codexSessions"])
            manifest = json.loads((self.lake / "raw/gap/manifest.json").read_text())
            self.assertEqual(manifest["filesCount"], 0)
            self.assertEqual(manifest["permission_gaps"][0]["key"], "macTelemetry/knowledgeC.db")
            with mock.patch.object(captureRaw, "ProcessPoolExecutor") as pool:
                pool.return_value.__enter__.return_value.map.side_effect = (
                    lambda fn, jobs, **kw: [(job[0], {"error": "inspection failed"}) for job in jobs]
                )
                with self.assertRaises(SystemExit) as exc:
                    captureRaw.main(["--skip-missing", "failure", "macLive/claudeHistory.jsonl", "macLive/codexSessions"])
                self.assertEqual(exc.exception.code, 1)
            self.assertEqual(json.loads((self.lake / "raw/failure/manifest.json").read_text())["errors"], 1)

    def test_daily_empty_home_and_skydive_only(self):
        script = LAKE_DIR.parent / "bin/dailyCapture.sh"
        for flags, expected in ((["--dry-run"], 0), ([], 1)):
            result = self.run_cli("bash", script, *flags)
            self.assertEqual(result.returncode, expected, result.stderr)
            self.assertIn("Skydive", result.stdout + result.stderr)
            self.assertIn(".claude", result.stdout + result.stderr)
        _create_sqlite(self.home / "Library/Application Support/com.openai.sky.dive/Tasks/a/primary.sqlite3")
        result = self.run_cli("bash", script, "--dry-run")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("macLive/skydiveTasks", result.stdout)
        self.assertRegex(result.stdout, r"1 source\(s\) matched, [1-9]\d* missing")
        self.assertFalse(self.lake.exists())

    def test_daily_personal_history_is_announced_and_can_be_skipped(self):
        self.history()
        (self.home / ".zsh_history").write_text("echo private\n")
        script = LAKE_DIR.parent / "bin/dailyCapture.sh"
        skipped = self.run_cli("bash", script, "--skip-personal-history")
        self.assertEqual(skipped.returncode, 0, skipped.stderr)
        self.assertIn("Skipping Chrome and Brave history", skipped.stdout)
        self.assertFalse(list(self.lake.glob("raw/*/macTelemetry/zshHistory*")))
        self.assertEqual(len(list(self.lake.glob("raw/*/macLive/claudeHistory.jsonl"))), 1)
        full = self.run_cli("bash", script)
        self.assertEqual(full.returncode, 0, full.stderr)
        self.assertIn("This run also copies Chrome and Brave history", full.stdout)
        self.assertEqual(len(list(self.lake.glob("raw/*/macTelemetry/zshHistory*"))), 1)

    def test_daily_claude_only_runs_tombstones(self):
        self.history()
        script = LAKE_DIR.parent / "bin/dailyCapture.sh"
        dry = self.run_cli("bash", script, "--dry-run")
        self.assertEqual(dry.returncode, 0, dry.stderr)
        self.assertRegex(dry.stdout, r"1 source\(s\) matched, [1-9]\d* missing")
        result = self.run_cli("bash", script)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(list(self.lake.glob("raw/*/macLive/claudeHistory.jsonl"))), 1)
        manifest = json.loads(next(self.lake.glob("raw/*/manifest.json")).read_text())
        missing = {entry.split()[0] for entry in manifest["missing"]}
        self.assertIn("macLive/codexSessions", missing)
        self.assertIn("macLive/skydiveTasks", missing)
        self.assertNotIn("macLive/claudeHistory.jsonl", missing)
        self.assertTrue((self.lake / "manifest/tombstones.json").is_file())


class CaptureRawPermissionGapTest(unittest.TestCase):
    def test_tcc_permission_error_on_optional_mac_telemetry_records_gap_and_seals(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            lake = root / "lake"
            claude_hist = home / ".claude" / "history.jsonl"
            claude_hist.parent.mkdir(parents=True, exist_ok=True)
            claude_hist.write_text('{"turn":1}\n', encoding="utf-8")

            knowledge = home / "Library" / "Application Support" / "Knowledge" / "knowledgeC.db"
            _create_sqlite(knowledge)

            real_copy_sqlite = captureRaw.copy_sqlite

            def fake_copy_sqlite(src: str, dst: str) -> str:
                if src.endswith("knowledgeC.db"):
                    raise PermissionError(errno.EPERM, "Operation not permitted", src)
                return real_copy_sqlite(src, dst)

            with (
                mock.patch.object(captureRaw, "HOME", str(home)),
                mock.patch.object(captureRaw, "LAKE", str(lake)),
                mock.patch.object(captureRaw, "copy_sqlite", side_effect=fake_copy_sqlite),
            ):
                captureRaw.main(["20261212_test", "macLive/claudeHistory.jsonl", "macTelemetry/knowledgeC.db"])

            final_dir = lake / "raw" / "20261212_test"
            self.assertTrue(final_dir.is_dir())
            self.assertFalse((lake / "raw" / "20261212_test.partial").exists())
            self.assertTrue((final_dir / "macLive" / "claudeHistory.jsonl").is_file())
            self.assertFalse((final_dir / "macTelemetry" / "knowledgeC.db").exists())

            snap_manifest_path = final_dir / "manifest.json"
            self.assertTrue(snap_manifest_path.is_file())
            mode = stat.S_IMODE(os.stat(snap_manifest_path).st_mode)
            self.assertEqual(mode & 0o222, 0, "manifest.json must be read-only after sealing")

            snap_manifest = json.loads(snap_manifest_path.read_text(encoding="utf-8"))
            self.assertEqual(snap_manifest["filesCount"], 1)
            self.assertEqual(len(snap_manifest["permission_gaps"]), 1)
            gap = snap_manifest["permission_gaps"][0]
            self.assertEqual(gap["kind"], "permission_gap")
            self.assertEqual(gap["key"], "macTelemetry/knowledgeC.db")
            self.assertEqual(gap["originPath"], str(knowledge))
            self.assertEqual(gap["reason"], "macos_tcc_permission_denied")

            cov_path = lake / "manifest" / "coverage20261212_test.json"
            self.assertTrue(cov_path.is_file())
            cov = json.loads(cov_path.read_text(encoding="utf-8"))
            self.assertEqual(len(cov["permission_gaps"]), 1)
            self.assertEqual(cov["permission_gaps"][0]["key"], "macTelemetry/knowledgeC.db")

            # Make temp dir writable for TemporaryDirectory cleanup
            subprocess.run(["chmod", "-R", "u+w", str(lake)], check=True)

    def test_permission_error_on_mac_live_still_fails_loudly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            lake = root / "lake"
            codex_db = home / ".codex" / "state_5.sqlite"
            _create_sqlite(codex_db)

            def fail_sqlite(src: str, dst: str) -> str:
                raise PermissionError(errno.EPERM, "Operation not permitted", src)

            with (
                mock.patch.object(captureRaw, "HOME", str(home)),
                mock.patch.object(captureRaw, "LAKE", str(lake)),
                mock.patch.object(captureRaw, "copy_sqlite", side_effect=fail_sqlite),
            ):
                with self.assertRaises(PermissionError):
                    captureRaw.main(["20261212_fail", "macLive/codexState.sqlite"])

            self.assertFalse((lake / "raw" / "20261212_fail").exists())

    def test_sqlite_glob_partial_tcc_gap_keeps_readable_profiles(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            lake = root / "lake"
            good = home / "Library" / "Application Support" / "Google" / "Chrome" / "Default" / "History"
            blocked = home / "Library" / "Application Support" / "Google" / "Chrome" / "Profile 1" / "History"
            _create_sqlite(good)
            _create_sqlite(blocked)

            real_copy_sqlite = captureRaw.copy_sqlite

            def partial_fail(src: str, dst: str) -> str:
                if "Profile 1" in src:
                    raise PermissionError(errno.EPERM, "Operation not permitted", src)
                return real_copy_sqlite(src, dst)

            with (
                mock.patch.object(captureRaw, "HOME", str(home)),
                mock.patch.object(captureRaw, "LAKE", str(lake)),
                mock.patch.object(captureRaw, "copy_sqlite", side_effect=partial_fail),
            ):
                captureRaw.main(["20261212_glob", "macTelemetry/browserHistory"])

            snap_manifest = json.loads((lake / "raw" / "20261212_glob" / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(snap_manifest["filesCount"], 1)
            self.assertEqual(len(snap_manifest["permission_gaps"]), 1)
            self.assertIn("Profile 1", snap_manifest["permission_gaps"][0]["originPath"])
            subprocess.run(["chmod", "-R", "u+w", str(lake)], check=True)

    def test_sqlite_glob_tcc_blocked_parent_dir_records_gap_not_missing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            lake = root / "lake"
            claude_hist = home / ".claude" / "history.jsonl"
            claude_hist.parent.mkdir(parents=True, exist_ok=True)
            claude_hist.write_text('{"turn":1}\n', encoding="utf-8")
            chrome_dir = home / "Library" / "Application Support" / "Google" / "Chrome"
            chrome_dir.mkdir(parents=True, exist_ok=True)

            real_listdir = os.listdir

            def fake_listdir(path: str):
                if str(path) == str(chrome_dir):
                    raise PermissionError(errno.EPERM, "Operation not permitted", str(path))
                return real_listdir(path)

            with (
                mock.patch.object(captureRaw, "HOME", str(home)),
                mock.patch.object(captureRaw, "LAKE", str(lake)),
                mock.patch.object(captureRaw.os, "listdir", side_effect=fake_listdir),
                mock.patch.object(captureRaw.globlib, "glob", return_value=[]),
            ):
                captureRaw.main(["20261212_glob_tcc", "macLive/claudeHistory.jsonl", "macTelemetry/browserHistory"])

            snap_manifest = json.loads((lake / "raw" / "20261212_glob_tcc" / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(snap_manifest["filesCount"], 1)
            self.assertEqual(snap_manifest["missing"], [])
            self.assertEqual(len(snap_manifest["permission_gaps"]), 1)
            self.assertEqual(snap_manifest["permission_gaps"][0]["key"], "macTelemetry/browserHistory")
            self.assertEqual(snap_manifest["permission_gaps"][0]["originPath"], str(chrome_dir))
            subprocess.run(["chmod", "-R", "u+w", str(lake)], check=True)

    def test_passthrough_journals_glob_matches_nested_subdirs_and_daily_script_includes_it(self) -> None:
        daily_script = (LAKE_DIR.parent / "bin" / "dailyCapture.sh").read_text(encoding="utf-8")
        self.assertIn("macLive/passthroughJournals", daily_script)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            lake = root / "lake"
            nested = home / "data" / "aiCorpus" / "live" / "passthrough" / "codexWire_001" / "passthrough.jsonl"
            nested.parent.mkdir(parents=True, exist_ok=True)
            nested.write_text('{"kind":"request","provider":"openai"}\n', encoding="utf-8")
            top = home / "data" / "aiCorpus" / "live" / "passthrough" / "top.jsonl"
            top.write_text('{"kind":"request","provider":"anthropic"}\n', encoding="utf-8")

            with (
                mock.patch.object(captureRaw, "HOME", str(home)),
                mock.patch.object(captureRaw, "LAKE", str(lake)),
            ):
                captureRaw.main(["20261213_pt", "macLive/passthroughJournals"])

            snap_manifest = json.loads((lake / "raw" / "20261213_pt" / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(snap_manifest["filesCount"], 2)
            self.assertEqual(snap_manifest["missing"], [])
            subprocess.run(["chmod", "-R", "u+w", str(lake)], check=True)

    def test_failed_capture_cleans_up_partial_dir_and_allows_retry(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            lake = root / "lake"
            claude_hist = home / ".claude" / "history.jsonl"
            claude_hist.parent.mkdir(parents=True, exist_ok=True)
            claude_hist.write_text('{"turn":1}\n', encoding="utf-8")
            codex_hist = home / ".codex" / "history.jsonl"
            codex_hist.parent.mkdir(parents=True, exist_ok=True)
            codex_hist.write_text('{"turn":2}\n', encoding="utf-8")

            real_copy = captureRaw._copy_tree_or_file

            def fail_second(src: str, dst: str, *, capture_stderr: bool = False):
                if src == str(codex_hist):
                    raise PermissionError(errno.EACCES, "Permission denied", src)
                return real_copy(src, dst, capture_stderr=capture_stderr)

            with (
                mock.patch.object(captureRaw, "HOME", str(home)),
                mock.patch.object(captureRaw, "LAKE", str(lake)),
                mock.patch.object(captureRaw, "_copy_tree_or_file", side_effect=fail_second),
            ):
                with self.assertRaises(PermissionError):
                    captureRaw.main(["20261215_retry", "macLive/claudeHistory.jsonl", "macLive/codexHistory.jsonl"])

            self.assertFalse((lake / "raw" / "20261215_retry.partial").exists())
            self.assertFalse((lake / "raw" / "20261215_retry").exists())

            # Retrying the exact same snapshot name succeeds immediately.
            with (
                mock.patch.object(captureRaw, "HOME", str(home)),
                mock.patch.object(captureRaw, "LAKE", str(lake)),
            ):
                captureRaw.main(["20261215_retry", "macLive/claudeHistory.jsonl", "macLive/codexHistory.jsonl"])
            self.assertTrue((lake / "raw" / "20261215_retry" / "manifest.json").is_file())
            subprocess.run(["chmod", "-R", "u+w", str(lake)], check=True)

    def test_denied_skydive_approvals_records_permission_gap_not_missing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            lake = root / "lake"
            claude_hist = home / ".claude" / "history.jsonl"
            claude_hist.parent.mkdir(parents=True, exist_ok=True)
            claude_hist.write_text('{"turn":1}\n', encoding="utf-8")
            soft_dir = home / "Library" / "Group Containers" / "2DC432GLL2.com.openai.sky.CUAService" / "Library" / "Application Support" / "Software"
            soft_dir.mkdir(parents=True, exist_ok=True)
            (soft_dir / "ComputerUseAppApprovals.json").write_text("{}\n", encoding="utf-8")
            soft_dir.chmod(0o000)
            try:
                with (
                    mock.patch.object(captureRaw, "HOME", str(home)),
                    mock.patch.object(captureRaw, "LAKE", str(lake)),
                ):
                    captureRaw.main(["20261215_approvals", "macLive/claudeHistory.jsonl", "macTelemetry/skydiveApprovals"])
            finally:
                soft_dir.chmod(0o700)

            snap_manifest = json.loads((lake / "raw" / "20261215_approvals" / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(snap_manifest["filesCount"], 1)
            self.assertEqual(snap_manifest["missing"], [])
            self.assertGreaterEqual(len(snap_manifest["permission_gaps"]), 1)
            self.assertTrue(all(g["key"] == "macTelemetry/skydiveApprovals" for g in snap_manifest["permission_gaps"]))
            subprocess.run(["chmod", "-R", "u+w", str(lake)], check=True)

    def test_failed_final_rename_rolls_back_manifest_and_allows_retry(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            lake = root / "lake"
            claude_hist = home / ".claude" / "history.jsonl"
            claude_hist.parent.mkdir(parents=True, exist_ok=True)
            claude_hist.write_text('{"turn":1}\n', encoding="utf-8")

            real_rename = os.rename
            calls = {"n": 0}

            def fail_second_rename(src: str, dst: str):
                calls["n"] += 1
                if calls["n"] == 2:
                    raise OSError(errno.ENOSPC, "No space left on device", dst)
                return real_rename(src, dst)

            with (
                mock.patch.object(captureRaw, "HOME", str(home)),
                mock.patch.object(captureRaw, "LAKE", str(lake)),
                mock.patch.object(captureRaw.os, "rename", side_effect=fail_second_rename),
            ):
                with self.assertRaises(OSError):
                    captureRaw.main(["20261215_enospc", "macLive/claudeHistory.jsonl"])

            self.assertFalse((lake / "raw" / "20261215_enospc").exists())
            self.assertFalse((lake / "raw" / "20261215_enospc.partial").exists())
            self.assertFalse((lake / "manifest" / "files20261215_enospc.jsonl").exists())
            self.assertFalse((lake / "manifest" / "files20261215_enospc.jsonl.partial").exists())

            with (
                mock.patch.object(captureRaw, "HOME", str(home)),
                mock.patch.object(captureRaw, "LAKE", str(lake)),
            ):
                captureRaw.main(["20261215_enospc", "macLive/claudeHistory.jsonl"])
            self.assertTrue((lake / "raw" / "20261215_enospc" / "manifest.json").is_file())
            self.assertTrue((lake / "manifest" / "files20261215_enospc.jsonl").is_file())
            subprocess.run(["chmod", "-R", "u+w", str(lake)], check=True)


if __name__ == "__main__":
    unittest.main()
