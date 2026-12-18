"""Run the reader and rebuild commands against isolated local stores."""
from __future__ import annotations

import http.client
from http.server import HTTPServer
import json
import os
from pathlib import Path
import platform
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock

V2 = Path(__file__).resolve().parents[1]
for path in (V2, V2 / "readers", V2 / "build", V2 / "inspector"):
    sys.path.insert(0, str(path))

import buildWarehouse
from server import CorpusEngine, make_handler
from testSkydive import _create_fixture_skydive_db
from testTeamupReader import _make_fake_launch


class RefreshWarehouseTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.env = {k: v for k, v in os.environ.items() if not k.startswith(("TF_", "AICORPUS_"))}
        self.env.update(HOME=str(self.home), PYTHONDONTWRITEBYTECODE="1")
        self.warehouse = self.home / "data/aiCorpus/warehouse"
        self.primary = self.home / "Library/Application Support/com.openai.sky.dive/Tasks/abcdef0123456789/primary.sqlite3"

    def refresh(self, *args, expected=0):
        result = subprocess.run(
            [sys.executable, str(V2 / "bin/refreshWarehouse.py"), "--json", *args],
            cwd=self.home, env=self.env, capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
        return json.loads(result.stdout)

    def engine(self, db):
        engine = CorpusEngine(db_path=db, labels_dir=self.home / "labels",
                              benchmark_dir=self.home / "bench", notes_db=self.home / "notes.sqlite")
        self.assertTrue(engine.warehouse_ready)
        self.addCleanup(engine._ro_con.close)
        self.addCleanup(engine.cursor().close)
        return engine

    def test_live_skydive_only_build_and_inspector(self):
        cipher = _create_fixture_skydive_db(self.primary)
        plan = self.refresh("--skydive-only", "--dry-run")
        self.assertEqual(plan["readers"][0]["status"], "planned")
        self.assertFalse(self.warehouse.exists())
        result = self.refresh("--skydive-only")
        self.assertTrue(result["ok"])
        self.assertEqual(len(result["readers"]), 1)
        self.assertGreater(result["readers"][0]["events"], 0)
        self.assertTrue(list(self.warehouse.glob("events/product=skydive/*.parquet")))
        engine = self.engine(self.warehouse / "corpus.duckdb")
        with HTTPServer(("127.0.0.1", 0), make_handler(engine, self.home)) as httpd:
            httpd.timeout = 5
            thread = threading.Thread(target=httpd.handle_request)
            thread.start()
            client = http.client.HTTPConnection(*httpd.server_address, timeout=5)
            try:
                client.request("GET", "/api/health")
                self.assertTrue(json.load(client.getresponse())["warehouseReady"])
            finally:
                client.close()
                thread.join(timeout=5)
        counts = engine.get_meta()["counts"]
        for table in ("events", "sessions"):
            n = engine.cursor().execute(f"select count(*) from {table} where product = 'skydive'").fetchone()[0]
            self.assertGreater(n, 0)
            self.assertEqual(n, counts[table])
        self.assertTrue(engine.cursor().execute(
            "select count(*) from events where contains(content_json, ?)", [cipher]).fetchone()[0])
        self.assertGreater(counts["humanMessages"], 0)
        for path, in engine.cursor().execute("select distinct lake_path from events").fetchall():
            self.assertTrue(path.startswith("live/skydive/"), path)
            self.assertNotIn("Users", Path(path).parts)

    def test_no_live_and_custom_paths_with_skysight_only(self):
        _create_fixture_skydive_db(self.primary)
        lake = self.home / "snapshots"
        warehouse = self.home / "other warehouse"
        db = self.home / "db/other.duckdb"
        self.env.update(TF_LAKE_DIR=str(lake), TF_WAREHOUSE_DIR=str(warehouse), TF_WAREHOUSE_DB=str(db))
        self.assertIn("dailyCapture.sh", self.refresh("--no-live", expected=1)["error"])
        segment = lake / "raw/first/macTelemetry/skysightSegments/s1"
        segment.mkdir(parents=True)
        (segment / "events.jsonl").write_text(json.dumps({
            "kind": "mouse.click", "timestamp": "2026-12-14T23:20:01Z", "id": 1,
        }) + "\n")
        self.refresh("--no-live", "--skip-build")
        self.assertFalse(db.exists())
        self.assertTrue(list(warehouse.glob("events/product=skysight/*.parquet")))
        self.refresh("--no-live")
        engine = self.engine(db)
        self.assertEqual(engine.get_meta()["counts"]["humanMessages"], 0)
        self.assertEqual(engine.query_messages({"q": ["review"]})["total"], 0)
        self.assertEqual(engine.cursor().execute("select distinct product from events").fetchall(), [("skysight",)])
        self.assertTrue(engine.cursor().execute("select bool_and(lake_path like 'raw/first/%') from events").fetchone()[0])
        self.assertTrue((lake / "manifest/tombstones.json").is_file())
        self.assertFalse(self.warehouse.exists())

    def test_live_codex_and_claude_paths_and_hosts(self):
        sid = "11111111-2222-3333-4444-555555555555"
        stamp = "2026-12-14T00:00:00.000Z"
        rollout = self.home / ".codex/sessions" / f"rollout-2026-12-14T00-00-00-{sid}.jsonl"
        transcript = self.home / ".claude/projects/test" / f"{sid}.jsonl"
        rollout.parent.mkdir(parents=True)
        transcript.parent.mkdir(parents=True)
        rollout.write_text(json.dumps({"timestamp": stamp, "type": "session_meta",
                                       "payload": {"id": sid, "cwd": "/tmp", "originator": "codex_exec"}}) + "\n")
        transcript.write_text(json.dumps({"timestamp": stamp, "type": "user", "sessionId": sid, "uuid": sid,
                                          "cwd": "/tmp", "message": {"role": "user", "content": "Review"}}) + "\n")
        self.refresh("--live")
        engine = self.engine(self.warehouse / "corpus.duckdb")
        expected_host = "mac" if platform.system() == "Darwin" else platform.system().lower()
        for table in ("events", "sessions"):
            rows = engine.cursor().execute(f"select product, host, lake_path from {table}").fetchall()
            self.assertEqual({r[0] for r in rows}, {"codex", "claudeCode"})
            for product, host, path in rows:
                self.assertEqual(host, expected_host, product)
                self.assertTrue(path.startswith(f"live/{product}/"), path)
                self.assertNotIn("Users", Path(path).parts)
                self.assertNotIn(str(self.home), path)
                self.assertEqual(Path(path).name, rollout.name if product == "codex" else transcript.name)

    def test_live_claude_history_and_missing_tools(self):
        history = self.home / ".claude/history.jsonl"
        history.parent.mkdir()
        history.write_text(json.dumps({"sessionId": "test", "display": "Review", "pastedContents": {}}) + "\n")
        report = self.refresh("--live", "--skip-build")
        statuses = {item["name"]: item for item in report["readers"]}
        self.assertGreater(statuses["claudeCodeHistory"]["events"], 0)
        self.assertEqual(statuses["codex"]["status"], "skipped")
        self.assertFalse((self.warehouse / "corpus.duckdb").exists())

    def test_codex_history_without_session_files_and_bad_reader(self):
        self.primary.parent.mkdir(parents=True)
        self.primary.write_bytes(b"not a sqlite database")
        history = self.home / ".codex/history.jsonl"
        history.parent.mkdir()
        history.write_text(json.dumps({"session_id": "test", "text": "Review", "ts": 1797285560}) + "\n")
        report = self.refresh(expected=1)
        statuses = {item["name"]: item for item in report["readers"]}
        self.assertEqual(statuses["skydive"]["status"], "failed")
        self.assertGreater(statuses["codex"]["events"], 0)
        self.assertEqual(report["build"], "ok")
        engine = self.engine(self.warehouse / "corpus.duckdb")
        self.assertEqual(engine.cursor().execute("select distinct product from events").fetchall(), [("codexHistory",)])

    def test_empty_teamup_directory_preserves_earlier_events(self):
        _make_fake_launch(self.home / ".teamup/runs", "20261213-010000-111-claude-audit",
                          session_id="test", thinking_text="Teamup reader test")
        self.refresh("--skip-build")
        files = list(self.warehouse.glob("events/product=teamup/*.parquet"))
        self.assertTrue(files)
        prior = {p: p.read_bytes() for p in files}
        (self.home / "data/aiCorpus/lake/raw/second/macLive/teamupRuns").mkdir(parents=True)
        self.refresh("--skip-build", "--no-live")
        for path, data in prior.items():
            self.assertEqual(path.read_bytes(), data)

    def test_thread_search_matches_words_inside_the_conversation(self):
        sessions = self.home / ".claude/projects/-tmp-demo"
        sessions.mkdir(parents=True)
        for sid, reply in (("aaaa1111", "The covenant test failed."), ("bbbb2222", "Nothing to report.")):
            rows = [
                {"type": "user", "uuid": f"{sid}-u", "sessionId": sid, "timestamp": "2026-12-01T10:00:00Z",
                 "cwd": "/tmp/demo", "message": {"role": "user", "content": "Check the model."}},
                {"type": "assistant", "uuid": f"{sid}-a", "parentUuid": f"{sid}-u", "sessionId": sid,
                 "timestamp": "2026-12-01T10:00:05Z", "cwd": "/tmp/demo",
                 "message": {"role": "assistant", "model": "claude-fable-5-2", "content": [{"type": "text", "text": reply}]}},
            ]
            (sessions / f"{sid}.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
        self.refresh()
        engine = self.engine(self.warehouse / "corpus.duckdb")
        found = lambda q: {i["sessionId"] for i in engine.query_sessions({"q": [q]})["items"]}
        self.assertEqual(found("COVENANT"), {"aaaa1111"})
        self.assertEqual(found("check the model"), {"aaaa1111", "bbbb2222"})
        self.assertEqual(found("bbbb"), {"bbbb2222"})
        self.assertEqual(found("no such words"), set())

    def test_memory_limit(self):
        with mock.patch.dict(os.environ, TF_DUCKDB_MEMORY_LIMIT="512MB"):
            self.assertEqual(buildWarehouse._duckdb_memory_limit(), "512MB")
        with mock.patch.dict(os.environ, TF_DUCKDB_MEMORY_LIMIT=""):
            for gib, expected in ((4, "4GB"), (32, "16GB"), (192, "64GB")):
                with mock.patch.object(os, "sysconf", side_effect=[gib * 2**18, 4096]):
                    self.assertEqual(buildWarehouse._duckdb_memory_limit(), expected)
            with mock.patch.object(os, "sysconf", side_effect=OSError):
                self.assertEqual(buildWarehouse._duckdb_memory_limit(), "8GB")

    def test_engine_hot_attaches_after_refresh_and_empty_histogram_shape(self):
        db = self.warehouse / "corpus.duckdb"
        engine = CorpusEngine(
            db_path=db,
            labels_dir=self.home / "labels",
            benchmark_dir=self.home / "bench",
            notes_db=self.home / "notes.sqlite",
        )
        self.assertFalse(engine.warehouse_ready)
        empty_meta = engine.get_meta()
        self.assertFalse(empty_meta["warehouseReady"])
        empty_hist = engine.get_events_histogram({"bucket": ["week"]})
        self.assertFalse(empty_hist["warehouseReady"])
        self.assertEqual(set(empty_hist["providers"]), {"claude", "codex", "gemini", "hermes", "other"})
        self.assertEqual(set(empty_hist["untimed"]["providers"]), {"claude", "codex", "gemini", "hermes", "other"})

        _create_fixture_skydive_db(self.primary)
        result = self.refresh("--skydive-only")
        self.assertTrue(result["ok"])

        meta = engine.get_meta(refresh=True)
        self.addCleanup(engine._ro_con.close)
        self.addCleanup(engine.cursor().close)
        self.assertTrue(engine.warehouse_ready)
        self.assertTrue(meta["warehouseReady"])
        self.assertGreater(meta["counts"]["events"], 0)
        self.assertGreater(engine.query_sessions({})["total"], 0)
        live_hist = engine.get_events_histogram({"bucket": ["week"]})
        self.assertIsNot(live_hist.get("warehouseReady"), False)
        self.assertIn("providers", live_hist["untimed"])

    def test_denied_live_skysight_dir_still_builds_skydive_warehouse(self):
        _create_fixture_skydive_db(self.primary)
        live_segs = self.home / "Library/Group Containers/2DC432GLL2.com.openai.sky.CUAService/Library/Caches/ComputerUse/Skysight/segments"
        live_segs.mkdir(parents=True)
        (live_segs / "seg1").mkdir()
        (live_segs / "seg1" / "events.jsonl").write_text('{"kind":"mouse.click"}\n')
        live_segs.chmod(0o000)
        try:
            result = self.refresh("--skydive-only")
            cli = subprocess.run(
                [sys.executable, str(V2 / "bin/refreshWarehouse.py"), "--skydive-only"],
                cwd=self.home, env=self.env, capture_output=True, text=True,
            )
        finally:
            live_segs.chmod(0o700)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["build"], "ok")
        self.assertEqual(len(result.get("permissionGaps") or []), 1, result)
        self.assertEqual(result["permissionGaps"][0]["source"], "macTelemetry/skysightSegments")
        self.assertEqual(cli.returncode, 0, cli.stdout + cli.stderr)
        self.assertIn("macTelemetry/skysightSegments", cli.stderr)
        engine = self.engine(self.warehouse / "corpus.duckdb")
        self.assertGreater(engine.get_meta()["counts"]["events"], 0)

    def test_reconstruct_parallel_task_help_and_codex_parent_selector(self):
        import duckdb
        import reconstructParallelTask

        proc = subprocess.run(
            [sys.executable, str(V2 / "build/reconstructParallelTask.py"), "--help"],
            cwd=self.home, env=self.env, capture_output=True, text=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("parent_session_id", proc.stdout)

        db = self.home / "mixed_parents.duckdb"
        con = duckdb.connect(str(db))
        con.execute("CREATE TABLE sessions (product VARCHAR, session_id VARCHAR, parent_session_id VARCHAR, last_ts TIMESTAMP)")
        con.execute("INSERT INTO sessions VALUES ('claudeCode', 'claude-parent', NULL, TIMESTAMP '2026-12-15 10:00:00')")
        con.execute("INSERT INTO sessions VALUES ('claudeCode', 'claude-child', 'claude-parent', TIMESTAMP '2026-12-15 11:00:00')")
        con.execute("INSERT INTO sessions VALUES ('codex', 'codex-parent', NULL, TIMESTAMP '2026-12-14 09:00:00')")
        con.execute("INSERT INTO sessions VALUES ('codex', 'codex-child', 'codex-parent', TIMESTAMP '2026-12-14 10:00:00')")
        con.execute("INSERT INTO sessions VALUES ('codex', 'orphan-child', 'missing-parent', TIMESTAMP '2026-12-15 12:00:00')")
        con.close()
        self.assertEqual(reconstructParallelTask._latest_parallel_parent(str(db)), "codex-parent")

    def test_incomplete_db_stays_not_ready_and_missing_fts_falls_back_cleanly(self):
        import duckdb

        incomplete = self.home / "incomplete.duckdb"
        con = duckdb.connect(str(incomplete))
        con.execute("CREATE TABLE events (event_id VARCHAR)")
        con.close()
        eng_inc = CorpusEngine(
            db_path=incomplete,
            labels_dir=self.home / "labels",
            benchmark_dir=self.home / "bench",
            notes_db=self.home / "notes_inc.sqlite",
        )
        self.assertFalse(eng_inc.warehouse_ready)
        self.assertFalse(eng_inc.get_meta()["warehouseReady"])

        _create_fixture_skydive_db(self.primary)
        self.refresh("--skydive-only")
        db = self.warehouse / "corpus.duckdb"
        # Drop FTS schema if created to simulate an offline DuckDB build where FTS was unavailable.
        wcon = duckdb.connect(str(db))
        wcon.execute("DROP SCHEMA IF EXISTS fts_main_human_messages CASCADE")
        wcon.close()
        eng = self.engine(db)
        self.assertFalse(eng._has_fts)
        res = eng.query_messages({"q": ["review"], "searchMode": ["fts"]})
        self.assertIn("items", res)
        self.assertIn("total", res)


if __name__ == "__main__":
    unittest.main()
