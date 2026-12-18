"""HTTP, SSE, and lossless-detail integration tests for v2/inspector/skydiveApi.py and /api/skydive/* routes."""

from __future__ import annotations

import hashlib
import http.client
import json
import os
import plistlib
import sqlite3
import sys
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any
from unittest import mock

HERE = Path(__file__).resolve().parent
V2_ROOT = HERE.parent
for _p in (str(HERE), str(V2_ROOT), str(V2_ROOT / "readers")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import server  # noqa: E402
import skydiveApi  # noqa: E402
from testSkydive import _create_fixture_skydive_db  # noqa: E402


class TestSkydiveBackup(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(mock.patch.dict(os.environ, TF_LAKE_SEAL_UCHG="0", HOME=str(root)))
        self.service = skydiveApi.SkydiveMonitorService(
            app_support_dir=root / "support",
            skydive_group_dir=root / "group",
            cua_group_dir=root / "cua",
            skysight_settings_path=root / "settings.json",
            prefs_path=root / "prefs.plist",
            lake_dir=root / "customLake",
        )
        self.primary = root / "support/Tasks/account/primary.sqlite3"

    def test_empty_then_primary_database_only(self):
        with self.assertRaisesRegex(FileNotFoundError, "No local Skydive files found yet. Launch Skydive"):
            self.service.run_backup_now()
        _create_fixture_skydive_db(self.primary)
        result = self.service.run_backup_now()
        self.assertTrue(result["ok"])
        self.assertEqual(result["capturedSources"], ["macLive/skydiveTasks"])
        self.assertEqual(result["skippedSources"], list(skydiveApi.SKYDIVE_CAPTURE_SOURCES[1:]))
        self.assertEqual(result["permissionGaps"], [])
        self.assertTrue(result["backup"]["backedUp"])
        snapshot = self.service.lake_dir / "raw" / result["snapshot"]
        self.assertEqual(len(list(snapshot.glob("macLive/skydiveTasks/*primary.sqlite3"))), 1)
        manifest = json.loads((snapshot / "manifest.json").read_text())
        self.assertCountEqual([entry.split()[0] for entry in manifest["missing"]], result["skippedSources"])

    def test_unreadable_skysight_folder_preserves_task_backup_and_permission_gap(self):
        _create_fixture_skydive_db(self.primary)
        segments = self.service.cua_group_dir / "Library/Caches/ComputerUse/Skysight/segments"
        segments.mkdir(parents=True)
        (segments / "events.jsonl").write_text("{}\n")
        segments.chmod(0o000)
        try:
            result = self.service.run_backup_now()
        finally:
            segments.chmod(0o700)
        self.assertTrue(result["ok"])
        self.assertEqual(result["capturedSources"], ["macLive/skydiveTasks"])
        self.assertNotIn("macTelemetry/skysightSegments", result["skippedSources"])
        self.assertEqual(len(result["skippedSources"]), 5)
        snapshot = self.service.lake_dir / "raw" / result["snapshot"]
        self.assertEqual(len(list(snapshot.glob("macLive/skydiveTasks/*primary.sqlite3"))), 1)
        manifest = json.loads((snapshot / "manifest.json").read_text())
        self.assertEqual(result["permissionGaps"], manifest["permission_gaps"])
        self.assertEqual([gap["key"] for gap in result["permissionGaps"]], ["macTelemetry/skysightSegments"])
        self.assertEqual(result["permissionGaps"][0]["originPath"], str(segments))

    def test_unreadable_activity_folder_preserves_task_backup_and_permission_gap(self):
        _create_fixture_skydive_db(self.primary)
        activity_dir = self.service.skydive_group_dir / "Library/Application Support/LocalInputStatistics"
        activity_dir.mkdir(parents=True)
        (activity_dir / "activity.sqlite3").write_text("placeholder\n")
        activity_dir.chmod(0o000)
        try:
            result = self.service.run_backup_now()
        finally:
            activity_dir.chmod(0o700)
        self.assertTrue(result["ok"])
        self.assertEqual(result["capturedSources"], ["macLive/skydiveTasks"])
        self.assertEqual([gap["key"] for gap in result["permissionGaps"]], ["macLive/skydiveActivity.sqlite"])
        self.assertFalse(list((self.service.lake_dir / "raw").glob("*.partial")))

    def test_permission_only_zero_file_backup_raises_permission_error(self):
        segments = self.service.cua_group_dir / "Library/Caches/ComputerUse/Skysight/segments"
        segments.mkdir(parents=True)
        (segments / "events.jsonl").write_text("{}\n")
        segments.chmod(0o000)
        try:
            with self.assertRaisesRegex(PermissionError, "copied 0 files"):
                self.service.run_backup_now()
        finally:
            segments.chmod(0o700)


class TestSkydiveApi(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="skydiveApiTest_"))).resolve()
        self.app_support = self.tmp / "skydive_support"
        self.sky_group = self.tmp / "sky_group"
        self.cua_group = self.tmp / "cua_group"
        self.settings_path = self.tmp / "skysight_settings.json"
        self.prefs_path = self.tmp / "com.openai.sky.dive.plist"
        self.lake_dir = self.tmp / "lake"

        self.account_id = "a5d8b8f541e3e199c8fa21d31ae081e2"
        self.db_path = self.app_support / "Tasks" / self.account_id / "primary.sqlite3"
        self.cipher_sample = _create_fixture_skydive_db(self.db_path)

        # Approvals + Skysight + LocalInputStatistics + Preferences
        soft = self.cua_group / "Library" / "Application Support" / "Software"
        soft.mkdir(parents=True, exist_ok=True)
        (soft / "ComputerUseAppApprovals.json").write_text(
            json.dumps({"approvedBundleIdentifiers": ["com.google.Chrome", "md.obsidian"]}),
            encoding="utf-8",
        )
        (soft / "MessagesReadDecisions.json").write_text(
            json.dumps({"readAccessPolicy": "allowAllChats", "chats": {}}), encoding="utf-8"
        )
        (soft / "MessagesSendApprovals.json").write_text(
            json.dumps({"allowAllChats": True, "approvedChats": {}}), encoding="utf-8"
        )
        self.settings_path.write_text(
            json.dumps({"observation": {"defaultApplicationBehavior": "observe", "defaultURLBehavior": "observe", "allowlist": [], "blocklist": [{"bundleID": "com.kagi.kagimacOS", "scope": "app"}]}}),
            encoding="utf-8",
        )
        self.prefs_path.write_bytes(
            plistlib.dumps({"skydive.launcherInput": "voice", "skydive.cursorSpeed": "fast", "skydive.launcherHistory": ["hello"]})
        )

        seg = self.cua_group / "Library" / "Caches" / "ComputerUse" / "Skysight" / "segments" / "2026-12-14T23-20-00Z"
        seg.mkdir(parents=True, exist_ok=True)
        (seg / "metadata.json").write_text(
            json.dumps({"id": seg.name, "startedAt": "2026-12-14T23:20:00Z", "eventCount": 2, "suppressedEventCount": 5}),
            encoding="utf-8",
        )
        (seg / "events.jsonl").write_text(
            json.dumps({"id": 1, "kind": "mouse.click", "timestamp": "2026-12-14T23:20:01Z", "app": {"name": "Google Chrome", "bundleIdentifier": "com.google.Chrome"}}) + "\n"
            + json.dumps({"id": 2, "kind": "window.changed", "timestamp": "2026-12-14T23:20:02Z", "app": {"name": "Finder", "bundleIdentifier": "com.apple.finder"}}) + "\n",
            encoding="utf-8",
        )

        act_db = self.sky_group / "Library" / "Application Support" / "LocalInputStatistics" / "activity.sqlite3"
        act_db.parent.mkdir(parents=True, exist_ok=True)
        c2 = sqlite3.connect(str(act_db))
        c2.execute("CREATE TABLE activity (local_hour TEXT, metric TEXT, total REAL NOT NULL, PRIMARY KEY(local_hour, metric))")
        c2.execute("INSERT INTO activity VALUES ('2026-12-14T15', 'clicks', 42.0)")
        c2.commit()
        c2.close()

        self.recorded_commands: list[list[str]] = []

        def _fake_runner(argv: list[str]) -> tuple[int, str, str]:
            self.recorded_commands.append(list(argv))
            return 0, "ok", ""

        self.svc = skydiveApi.SkydiveMonitorService(
            app_support_dir=self.app_support,
            skydive_group_dir=self.sky_group,
            cua_group_dir=self.cua_group,
            skysight_settings_path=self.settings_path,
            prefs_path=self.prefs_path,
            lake_dir=self.lake_dir,
            passthrough_status_fn=lambda: {
                "running": True,
                "baseUrl": "http://127.0.0.1:9999",
                "chatgptBaseUrl": "http://127.0.0.1:9999/chatgpt",
                "openaiBaseUrl": "http://127.0.0.1:9999/openai/v1",
                "requestsCaptured": 3,
                "skydiveMatchesCaptured": 1,
                "lastSkydiveMatchUtc": "2026-12-14T23:20:00Z",
                "tlsVerificationIntact": True,
            },
            command_runner=_fake_runner,
        )
        self.shutdown_event = threading.Event()
        # Boot CorpusEngine with NO corpus.duckdb (proving zero-warehouse Skydive monitor!)
        self.engine = server.CorpusEngine(
            db_path=self.tmp / "missing_corpus.duckdb",
            labels_dir=self.tmp / "labels",
            benchmark_dir=self.tmp / "bench",
            notes_db=self.tmp / "notes.sqlite",
        )
        dist = self.tmp / "dist"
        dist.mkdir()
        (dist / "index.html").write_text("<html><head></head><body>ok</body></html>", encoding="utf-8")
        handler_cls = server.make_handler(
            self.engine,
            dist,
            skydive_service=self.svc,
            shutdown_event=self.shutdown_event,
        )
        self.token = handler_cls.ACTION_TOKEN
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.shutdown_event.set()
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=3.0)

    def _get(self, path: str) -> tuple[int, dict[str, Any]]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        conn.request("GET", path, headers={"Host": f"127.0.0.1:{self.port}"})
        resp = conn.getresponse()
        body = resp.read().decode("utf-8", "replace")
        conn.close()
        return resp.status, json.loads(body)

    def _post(self, path: str, payload: dict[str, Any], *, with_token: bool = True) -> tuple[int, dict[str, Any]]:
        raw = json.dumps(payload).encode("utf-8")
        hdrs = {
            "Host": f"127.0.0.1:{self.port}",
            "Content-Type": "application/json",
            "Content-Length": str(len(raw)),
        }
        if with_token:
            hdrs["X-TF-Insights-Action"] = "1"
            hdrs["X-TF-Insights-Token"] = self.token
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        conn.request("POST", path, body=raw, headers=hdrs)
        resp = conn.getresponse()
        body = resp.read().decode("utf-8", "replace")
        conn.close()
        return resp.status, json.loads(body)

    def test_status_tasks_history_record_exposure_and_sse(self) -> None:
        st, data = self._get("/api/skydive/status")
        self.assertEqual(st, 200)
        self.assertTrue(data["installed"])
        self.assertEqual(data["summary"]["tasksTotal"], 2)
        self.assertEqual(data["summary"]["tasksHidden"], 1)
        self.assertEqual(data["summary"]["historyTotal"], 3)
        self.assertEqual(data["summary"]["historyUnlinked"], 1)
        self.assertEqual(data["summary"]["historyMultiTask"], 1)
        self.assertEqual(data["permissionsSummary"]["approvedAppsCount"], 2)
        self.assertTrue(data["permissionsSummary"]["messagesSendAllowAll"])
        self.assertEqual(data["permissionsSummary"]["skysightSuppressed"], 5)
        self.assertEqual(data["transport"]["skydiveMatchesCaptured"], 1)

        # Hidden filter returns hidden task only
        st_h, hidden_tasks = self._get("/api/skydive/tasks?filter=hidden")
        self.assertEqual(st_h, 200)
        self.assertEqual(hidden_tasks["total"], 1)
        self.assertTrue(hidden_tasks["items"][0]["hidden"])

        # Unlinked history filter returns empty-task_ids record
        st_u, unlinked = self._get("/api/skydive/history?unlinked=1")
        self.assertEqual(st_u, 200)
        self.assertEqual(unlinked["total"], 1)
        self.assertEqual(unlinked["items"][0]["id"], "h-unlinked")

        # Lossless record detail returns exact verbatim ciphertext and SHA-256
        st_r, rec = self._get("/api/skydive/record?kind=history_item&id=h-multi")
        self.assertEqual(st_r, 200)
        self.assertEqual(rec["ciphertext"], self.cipher_sample)
        self.assertEqual(rec["ciphertextSha256"], hashlib.sha256(self.cipher_sample.encode("utf-8")).hexdigest())

        # Exposure endpoint cross-references observed vs approved apps + hourly stats
        st_e, exp = self._get("/api/skydive/exposure")
        self.assertEqual(st_e, 200)
        self.assertEqual(exp["skysight"]["observedAndApprovedCount"], 1)
        self.assertEqual(exp["localInputStats"]["totals"]["clicks"], 42.0)

        # SSE stream yields initial snapshot and exits cleanly when maxEvents=1
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        conn.request("GET", "/api/skydive/stream?maxEvents=1", headers={"Host": f"127.0.0.1:{self.port}"})
        resp = conn.getresponse()
        self.assertEqual(resp.status, 200)
        self.assertIn("text/event-stream", resp.getheader("Content-Type", ""))
        sse_body = resp.read().decode("utf-8", "replace")
        conn.close()
        self.assertIn("event: snapshot", sse_body)

    def test_empty_machine_without_skydive_returns_clean_not_installed(self) -> None:
        empty_svc = skydiveApi.SkydiveMonitorService(
            app_support_dir=self.tmp / "nope1",
            skydive_group_dir=self.tmp / "nope2",
            cua_group_dir=self.tmp / "nope3",
            skysight_settings_path=self.tmp / "nope4.json",
            prefs_path=self.tmp / "nope5.plist",
            lake_dir=self.tmp / "nope_lake",
        )
        st = empty_svc.get_status()
        self.assertTrue(st["ok"])
        self.assertFalse(st["installed"])
        self.assertEqual(empty_svc.list_tasks()["total"], 0)
        self.assertEqual(empty_svc.list_history()["total"], 0)

    def test_histogram_classification_and_session_controls(self) -> None:
        st, data = self._get("/api/skydive/status?window=all")
        self.assertEqual(st, 200)
        self.assertIsNotNone(data.get("histogram"))
        self.assertGreaterEqual(len(data["histogram"]["buckets"]), 12)
        self.assertIn("tasksByTheme", data["summary"])
        self.assertIn("tasksByTone", data["summary"])

        # Hands-Off / Guide Only toggle updates ComputerUseAppApprovals.json atomically
        st1, r1 = self._post("/api/skydive/approvals", {"bundleId": "com.google.Chrome", "approved": False})
        self.assertEqual(st1, 200)
        self.assertFalse(r1["approved"])
        self.assertNotIn("com.google.Chrome", r1["approvedBundleIdentifiers"])

        st1b, r1b = self._post("/api/skydive/approvals", {"bundleId": "com.obsproject.obs-studio", "approved": True})
        self.assertEqual(st1b, 200)
        self.assertIn("com.obsproject.obs-studio", r1b["approvedBundleIdentifiers"])

        # Bad bundle ID rejected 400
        st_bad, _ = self._post("/api/skydive/approvals", {"bundleId": "../etc/passwd", "approved": False})
        self.assertEqual(st_bad, 400)

        # Messages lock toggle
        st2, r2 = self._post("/api/skydive/messages-policy", {"readAllowAll": False, "sendAllowAll": False})
        self.assertEqual(st2, 200)
        self.assertFalse(r2["messagesReadAllowAll"])
        self.assertFalse(r2["messagesSendAllowAll"])
        self.assertEqual(r2["messagesReadPolicy"], "askPerChat")

        # Skysight observation blocklist toggle uses exact {"bundleID", "scope": "app"} schema
        st3, r3 = self._post("/api/skydive/observation-blocklist", {"bundleId": "com.apple.finder", "blocked": True})
        self.assertEqual(st3, 200)
        self.assertTrue(r3["blocked"])
        saved_settings = json.loads(self.settings_path.read_text(encoding="utf-8"))
        self.assertTrue(any(e.get("bundleID") == "com.apple.finder" for e in saved_settings["observation"]["blocklist"]))

        # Preferences update (voice/text + cursorSpeed)
        st4, r4 = self._post("/api/skydive/preferences", {"launcherInput": "text", "cursorSpeed": "slow"})
        self.assertEqual(st4, 200)
        self.assertEqual(r4["launcherInput"], "text")
        self.assertEqual(r4["cursorSpeed"], "slow")
        st4_bad, _ = self._post("/api/skydive/preferences", {"cursorSpeed": "warp9"})
        self.assertEqual(st4_bad, 400)

        # App control (focus / restart / stop) runs argv-only commands via injected runner
        st5, r5 = self._post("/api/skydive/control", {"action": "restart"})
        self.assertEqual(st5, 200)
        self.assertTrue(any("/usr/bin/osascript" in cmd for cmd in self.recorded_commands))
        self.assertTrue(any("/usr/bin/open" in cmd for cmd in self.recorded_commands))
        st5_bad, _ = self._post("/api/skydive/control", {"action": "rm -rf /"})
        self.assertEqual(st5_bad, 400)

        # Backup-now invokes captureRaw.py with exact Skydive sources
        with (
            mock.patch.dict(os.environ, TF_LAKE_SEAL_UCHG="0"),
            mock.patch.object(self.svc, "_command_runner", None),
            mock.patch.object(self.svc, "_run_argv", wraps=self.svc._run_argv) as capture,
        ):
            st6, r6 = self._post("/api/skydive/backup-now", {})
        self.assertEqual(st6, 200)
        self.assertIn("_skydiveLive", r6["snapshot"])
        argv = capture.call_args.args[0]
        self.assertEqual(Path(argv[1]).name, "captureRaw.py")
        self.assertIn("--skip-missing", argv)
        self.assertEqual(r6["skippedSources"], ["macTelemetry/skydiveAnalytics.sqlite"])
        self.assertEqual(argv[-7:], list(skydiveApi.SKYDIVE_CAPTURE_SOURCES))
        self.assertEqual(r6["capturedSources"], [s for s in skydiveApi.SKYDIVE_CAPTURE_SOURCES if s not in r6["skippedSources"]])
        self.assertEqual(r6["permissionGaps"], [])

        # Missing token rejected 403
        st_unauth, _ = self._post("/api/skydive/control", {"action": "focus"}, with_token=False)
        self.assertEqual(st_unauth, 403)

    def test_hardening_config_write_guards_concurrency_and_voice_with_editor(self) -> None:
        import concurrent.futures

        soft = self.cua_group / "Library" / "Application Support" / "Software"
        approvals_path = soft / "ComputerUseAppApprovals.json"
        msg_read_path = soft / "MessagesReadDecisions.json"
        msg_send_path = soft / "MessagesSendApprovals.json"

        # 1. Concurrent RMW toggles must preserve all 20 entries without lost updates.
        def add_one(idx: int) -> None:
            self.svc.set_app_approval(bundle_id=f"com.example.app{idx:02d}", approved=True)

        with concurrent.futures.ThreadPoolExecutor(max_workers=10) as ex:
            list(ex.map(add_one, range(20)))
        saved_approvals = json.loads(approvals_path.read_text(encoding="utf-8"))["approvedBundleIdentifiers"]
        for idx in range(20):
            self.assertIn(f"com.example.app{idx:02d}", saved_approvals)

        # 2. Corrupt JSON files must NEVER be overwritten or reset by any config writer.
        corrupt_text = "{truncated json"
        approvals_path.write_text(corrupt_text, encoding="utf-8")
        with self.assertRaises(RuntimeError):
            self.svc.set_app_approval(bundle_id="com.example.new", approved=True)
        self.assertEqual(approvals_path.read_text(encoding="utf-8"), corrupt_text)

        msg_read_path.write_text(corrupt_text, encoding="utf-8")
        with self.assertRaises(RuntimeError):
            self.svc.set_messages_policy(read_allow_all=False)
        self.assertEqual(msg_read_path.read_text(encoding="utf-8"), corrupt_text)

        msg_send_path.write_text(corrupt_text, encoding="utf-8")
        with self.assertRaises(RuntimeError):
            self.svc.set_messages_policy(send_allow_all=False)
        self.assertEqual(msg_send_path.read_text(encoding="utf-8"), corrupt_text)

        self.settings_path.write_text(corrupt_text, encoding="utf-8")
        with self.assertRaises(RuntimeError):
            self.svc.set_observation_block(bundle_id="com.apple.Safari", blocked=True)
        self.assertEqual(self.settings_path.read_text(encoding="utf-8"), corrupt_text)

        # 3. Case-preserving voiceWithEditor works cleanly.
        res_vwe = self.svc.set_preferences(launcher_input="voiceWithEditor")
        self.assertEqual(res_vwe["launcherInput"], "voiceWithEditor")
        saved_plist = plistlib.loads(self.prefs_path.read_bytes())
        self.assertEqual(saved_plist["skydive.launcherInput"], "voiceWithEditor")

    def test_hardening_rtc_guard_schema_resilience_exposure_cache_and_multi_account(self) -> None:
        import time as _time

        # 1. Active RTC session blocks stop/restart with 409 unless force=True.
        con = sqlite3.connect(str(self.db_path))
        con.execute("DELETE FROM rtc_reservation")
        con.execute(
            "INSERT INTO rtc_reservation (id, pid, encrypted) VALUES (?, ?, ?)",
            ("rtc-live-1", os.getpid(), b"enc-bytes"),
        )
        con.commit()
        con.close()

        st_block, r_block = self._post("/api/skydive/control", {"action": "restart"})
        self.assertEqual(st_block, 409, r_block)
        self.assertFalse(r_block["ok"])
        self.assertEqual(r_block.get("code"), "rtc_active")

        st_force, r_force = self._post("/api/skydive/control", {"action": "restart", "force": True})
        self.assertEqual(st_force, 200, r_force)
        self.assertTrue(r_force["ok"])

        # 2. Stopped pass-through logger never emits port-0 setupSnippets and exposes transportCaveat.
        stopped_svc = skydiveApi.SkydiveMonitorService(
            app_support_dir=self.app_support,
            skydive_group_dir=self.sky_group,
            cua_group_dir=self.cua_group,
            skysight_settings_path=self.settings_path,
            prefs_path=self.prefs_path,
            lake_dir=self.lake_dir,
            passthrough_status_fn=lambda: {"running": False, "baseUrl": "http://127.0.0.1:0"},
        )
        stopped_st = stopped_svc.get_status()
        self.assertIsNone(stopped_st["transport"]["setupSnippets"])
        self.assertIn("supports_websockets=false", stopped_st["transport"]["transportCaveat"])

        # 3. _exposure_cache key isolates earliest_skydive_task_ts and ignores dot-dirs in segments.
        dot_seg = self.cua_group / "Library" / "Caches" / "ComputerUse" / "Skysight" / "segments" / ".DS_Store_dir"
        dot_seg.mkdir(exist_ok=True)
        e_none = self.svc.get_exposure(earliest_skydive_task_ts=None)
        self.assertEqual(e_none["skysight"]["eventsPredatingFirstSkydiveTask"], 0)
        # Timestamp far in future (Dec 2026+): both events on 2026-12-14T23:20Z must predate it!
        e_future = self.svc.get_exposure(earliest_skydive_task_ts=1797400000.0)
        self.assertEqual(e_future["skysight"]["eventsPredatingFirstSkydiveTask"], 2)

        # 4. Schema resilience: ISO timestamps, bool in task_ids, BLOB file ciphertext, missing ref tables,
        # bad JSON record, long plaintext textTruncated, pagination tail/hasMore, and multi-account expiry.
        sec_acc = "b9998887776665554443332221110000"
        sec_db = self.app_support / "Tasks" / sec_acc / "primary.sqlite3"
        sec_db.parent.mkdir(parents=True, exist_ok=True)
        now = _time.time()
        c = sqlite3.connect(str(sec_db))
        c.execute("CREATE TABLE tasks (id INTEGER PRIMARY KEY, record BLOB, wire_bytes INTEGER)")
        c.execute(
            "CREATE TABLE history_items (id TEXT PRIMARY KEY, kind TEXT, created TEXT, expires_at REAL, revision INTEGER, record BLOB)"
        )
        c.execute("CREATE TABLE files (id TEXT PRIMARY KEY, owner_task_id INTEGER, revision INTEGER, ciphertext BLOB, wire_bytes INTEGER)")
        c.execute(
            "INSERT INTO tasks VALUES (1, ?, 50)",
            (json.dumps({"title": "ISO Task", "created": "2026-12-14T23:00:00Z", "activated": "not-a-ts"}).encode("utf-8"),),
        )
        c.execute("INSERT INTO tasks VALUES (2, ?, 12)", (b"{bad-json",))
        long_text = "A" * 310
        c.execute(
            "INSERT INTO history_items VALUES (?, ?, ?, ?, ?, ?)",
            (
                "h-iso-1",
                "user_text",
                "2026-12-14T23:05:00Z",
                now + 3600.0 * 4.0,  # Expiring in 4 hours (< 24h)
                1,
                json.dumps({"task_ids": [True, False, 1, "notnum"], "text": long_text}).encode("utf-8"),
            ),
        )
        for i in range(5):
            c.execute(
                "INSERT INTO history_items VALUES (?, ?, ?, ?, ?, ?)",
                (
                    f"h-seq-{i}",
                    "command",
                    str(now - 100 + i),
                    now + 3600.0 * 10.0,
                    1,
                    json.dumps({"task_ids": [1], "ciphertext": f"cipher-{i}"}).encode("utf-8"),
                ),
            )
        raw_blob = b"\x80\x81\x82binary-ciphertext-bytes"
        c.execute("INSERT INTO files VALUES ('f-blob', 1, 1, ?, ?)", (raw_blob, len(raw_blob)))
        c.commit()
        c.close()

        # Primary account status must surface secondary account's <24h expiry!
        st_multi = self.svc.get_status(account=self.account_id)
        all_exp = st_multi["allAccountsExpiry"]
        self.assertEqual(all_exp["accountsChecked"], 2)
        self.assertEqual(len(all_exp["secondaryExpiringWithin24h"]), 1)
        self.assertEqual(all_exp["secondaryExpiringWithin24h"][0]["accountId"], sec_acc)

        # Secondary account parses cleanly with bool filtered out, textTruncated set, tail pagination, BLOB file detail, and bad JSON task detail.
        hist_page = self.svc.list_history(account=sec_acc, task_id=1, limit=2, offset=0)
        self.assertEqual(hist_page["total"], 6)
        self.assertTrue(hist_page["hasMore"])
        self.assertEqual(len(hist_page["items"]), 2)
        iso_item = next(it for it in self.svc.list_history(account=sec_acc, task_id=1, limit=10)["items"] if it["id"] == "h-iso-1")
        self.assertEqual(iso_item["taskIds"], [1])
        self.assertTrue(iso_item["textTruncated"])
        self.assertEqual(iso_item["textFullChars"], 310)

        hist_tail = self.svc.list_history(account=sec_acc, task_id=1, limit=2, tail=True)
        self.assertEqual(hist_tail["offset"], 4)
        self.assertFalse(hist_tail["hasMore"])
        self.assertTrue(hist_tail["truncatedBefore"])
        self.assertEqual(hist_tail["items"][-1]["id"], "h-seq-4")

        file_det = self.svc.get_record_detail(record_kind="file", record_id="f-blob", account=sec_acc)
        self.assertEqual(file_det["ciphertextEncoding"], "base64")
        self.assertEqual(file_det["ciphertextSha256"], hashlib.sha256(raw_blob).hexdigest())
        self.assertEqual(file_det["taskRefs"], [])

        bad_task_det = self.svc.get_record_detail(record_kind="task", record_id="2", account=sec_acc)
        self.assertIsNone(bad_task_det["parsed"])
        self.assertEqual(bad_task_det["rawJson"], "{bad-json")


if __name__ == "__main__":
    unittest.main(verbosity=2)
