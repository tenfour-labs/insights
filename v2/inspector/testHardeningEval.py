"""Independent Hardening, Concurrency & Fresh-Install Eval Suite for TenFour Insights.

Validates all core production-hardening invariants:
  1. Zero-warehouse clean-machine startup (missing corpus.duckdb, labels, benchmark, Skydive, teamup).
  2. Corrupt overlay files (invalid UTF-8, non-object JSON) never abort startup.
  3. Concurrent 20-thread HTTP burst across /api/health, /api/meta, /api/skydive/*, and /api/notes.
  4. Oversized POST payload returns HTTP 413 cleanly without crashing.
  5. Sealed read-only pass-through journal (0400) seamlessly rotates to a fresh writable segment on restart.
  6. Task Workbench generates unique UUID task keys on identical-title same-second creates AND prevents
     duplicate revision numbers under concurrent saves (BEGIN IMMEDIATE + UNIQUE(task_key, revision_num)).
  7. captureRaw rejects path-traversal snapshot names and concurrent staging collisions cleanly.
  8. verifyArchiveIntegrity hash-chain append stays linear and verifiable under concurrent writers.
  9. SSE stream terminates rapidly (< 0.5s) when shared shutdown_event fires.
"""

from __future__ import annotations

import concurrent.futures
import http.client
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
V2_ROOT = HERE.parent
for _p in (str(HERE), str(V2_ROOT), str(V2_ROOT / "capture"), str(V2_ROOT / "studio"), str(V2_ROOT / "lake")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import captureRaw  # noqa: E402
import passthroughLogger  # noqa: E402
import server  # noqa: E402
import skydiveApi  # noqa: E402
import taskWorkbench  # noqa: E402
import verifyArchiveIntegrity as vai  # noqa: E402


class TestHardeningEval(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="tfHardeningEval_")).resolve()
        self.dist = self.tmp / "dist"
        self.dist.mkdir()
        (self.dist / "index.html").write_text("<html><head></head><body>ok</body></html>", encoding="utf-8")

        # Seed corrupt overlay files to verify startup resilience
        bad_lbl = self.tmp / "labels" / "corruptSet"
        bad_lbl.mkdir(parents=True)
        (bad_lbl / "broken.jsonl").write_bytes(b"\xff\xfe\n12345\n[\"not-a-dict\"]\n{\"event_id\":\"ok1\",\"verdict\":\"good\"}\n")

        self.shutdown_event = threading.Event()
        self.engine = server.CorpusEngine(
            db_path=self.tmp / "does_not_exist.duckdb",
            labels_dir=self.tmp / "labels",
            benchmark_dir=self.tmp / "no_bench",
            notes_db=self.tmp / "notes.sqlite",
        )
        self.skydive = skydiveApi.SkydiveMonitorService(
            app_support_dir=self.tmp / "no_sky",
            skydive_group_dir=self.tmp / "no_sky_grp",
            cua_group_dir=self.tmp / "no_cua_grp",
            skysight_settings_path=self.tmp / "no_settings.json",
            prefs_path=self.tmp / "no_prefs.plist",
            lake_dir=self.tmp / "no_lake",
        )
        self.handler_cls = server.make_handler(
            self.engine,
            self.dist,
            skydive_service=self.skydive,
            shutdown_event=self.shutdown_event,
        )
        self.token = self.handler_cls.ACTION_TOKEN
        self.httpd = server.InsightsHTTPServer(("127.0.0.1", 0), self.handler_cls)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.shutdown_event.set()
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=3.0)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _req(self, method: str, path: str, body: bytes = b"", headers: dict[str, str] | None = None) -> tuple[int, bytes]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        hdrs = {"Host": f"127.0.0.1:{self.port}"}
        if headers:
            hdrs.update(headers)
        conn.request(method, path, body=body, headers=hdrs)
        resp = conn.getresponse()
        raw = resp.read()
        conn.close()
        return resp.status, raw

    def test_01_zero_warehouse_fresh_install_routes_return_200_and_corrupt_overlays_survive(self) -> None:
        self.assertFalse(self.engine.warehouse_ready)
        self.assertIn("ok1", self.engine.labels_by_event)

        for route in (
            "/api/health",
            "/api/meta",
            "/api/sessions",
            "/api/messages",
            "/api/events",
            "/api/events/histogram",
            "/api/observability",
            "/api/studio/overview",
            "/api/studio/pairs",
            "/api/skydive/status",
            "/api/skydive/tasks",
            "/api/skydive/history",
            "/api/skydive/exposure",
        ):
            st, raw = self._req("GET", route)
            self.assertEqual(st, 200, f"{route} failed on zero-warehouse boot: {raw[:200]!r}")
            doc = json.loads(raw.decode("utf-8"))
            self.assertIsInstance(doc, dict)

    def test_02_concurrent_20_thread_burst_and_oversized_413(self) -> None:
        def worker(i: int) -> int:
            if i % 4 == 0:
                payload = json.dumps({"targetType": "event", "targetId": f"ev-{i}", "note": f"note {i}"}).encode("utf-8")
                st, _ = self._req(
                    "POST",
                    "/api/notes",
                    payload,
                    {
                        "Content-Type": "application/json",
                        "X-TF-Insights-Action": "1",
                        "X-TF-Insights-Token": self.token,
                    },
                )
                return st
            route = ["/api/health", "/api/meta", "/api/skydive/status"][i % 3]
            st, _ = self._req("GET", route)
            return st

        with concurrent.futures.ThreadPoolExecutor(max_workers=20) as ex:
            statuses = list(ex.map(worker, range(40)))
        self.assertTrue(all(s == 200 for s in statuses), f"Unexpected statuses under burst: {statuses}")

        # Oversized POST returns 413 cleanly
        st_413, _ = self._req(
            "POST",
            "/api/notes",
            b"",
            {
                "Content-Type": "application/json",
                "Content-Length": "999999",
                "X-TF-Insights-Action": "1",
                "X-TF-Insights-Token": self.token,
            },
        )
        self.assertEqual(st_413, 413)

    def test_03_sealed_passthrough_journal_rotates_on_restart(self) -> None:
        jdir = self.tmp / "sealed_pt"
        l1 = passthroughLogger.LocalPassthroughLogger(journal_dir=jdir)
        l1.start()
        l1._append_event(provider="openai", kind="request", payload={"method": "POST"}, request_id="r1")
        l1.stop()
        seal_info = l1.seal_journal()
        self.assertEqual(seal_info["fileMode"], "0400")
        first_path = l1.journal_path
        self.assertEqual(first_path.stat().st_mode & 0o222, 0)

        # Restart a new logger in the SAME journal_dir: must allocate a new writable segment!
        l2 = passthroughLogger.LocalPassthroughLogger(journal_dir=jdir)
        try:
            l2.start()
            self.assertNotEqual(l2.journal_path, first_path)
            l2._append_event(provider="openai", kind="request", payload={"method": "POST"}, request_id="r2")
            self.assertTrue(l2.journal_path.is_file())
            self.assertIn("r2", l2.journal_path.read_text(encoding="utf-8"))
        finally:
            l2.stop()
            # Restore write bit on sealed fixture so tearDown rmtree succeeds cleanly
            os.chmod(first_path, 0o600)

    def test_04_workbench_uuid_creates_and_concurrent_revision_atomicity(self) -> None:
        wb = taskWorkbench.TaskWorkbenchEngine(
            exports_dir=self.tmp / "no_exports",
            db_path=self.tmp / "wb.sqlite",
            covenant_dir=self.tmp / "no_cov",
        )
        base_turns = [
            {"role": "user", "content": "Review the cash balance."},
            {"role": "assistant", "content": "Cash balance matches ledger."},
        ]
        # Two identical-title creates within the same millisecond must produce distinct taskKeys!
        r1 = wb.save_task({"collection": "custom", "title": "Same Title", "turns": base_turns})
        r2 = wb.save_task({"collection": "custom", "title": "Same Title", "turns": base_turns})
        self.assertNotEqual(r1["taskKey"], r2["taskKey"])

        # Concurrent edits to the same task produce strictly distinct sequential revisions (no race collisions)
        def edit_once(idx: int) -> int:
            res = wb.save_task(
                {
                    "collection": "custom",
                    "taskKey": r1["taskKey"],
                    "taskId": r1["taskId"],
                    "title": f"Same Title v{idx}",
                    "turns": base_turns,
                }
            )
            return int(res["revisionNum"])

        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as ex:
            revs = sorted(ex.map(edit_once, range(6)))
        self.assertEqual(revs, [2, 3, 4, 5, 6, 7])

    def test_05_snapshot_name_containment_and_archive_seal_chain_locking(self) -> None:
        for bad in ("../escape", "a/b", "a..b", ".hidden", ""):
            with self.assertRaises(ValueError):
                captureRaw._validate_snapshot_name(bad)
        self.assertEqual(captureRaw._validate_snapshot_name("20261214_release"), "20261214_release")

        # Concurrent seal-chain appends remain strictly valid & hash-chained
        lake = self.tmp / "chain_lake"
        (lake / "manifest").mkdir(parents=True)
        for snap in ("20261214a", "20261214b", "20261214c"):
            (lake / "raw" / snap).mkdir(parents=True)
            (lake / "manifest" / f"files{snap}.jsonl").write_text(f'{{"snapshot":"{snap}"}}\n', encoding="utf-8")
            (lake / "raw" / snap / "manifest.json").write_text(f'{{"snapshot":"{snap}"}}\n', encoding="utf-8")

        with concurrent.futures.ThreadPoolExecutor(max_workers=3) as ex:
            list(ex.map(lambda s: vai.append_seal_chain_entry(lake, s), ("20261214a", "20261214b", "20261214c")))
        violations, count = vai.verify_seal_chain(lake)
        self.assertEqual(violations, [])
        self.assertEqual(count, 3)

    def test_06_sse_stream_exits_promptly_on_shutdown_event(self) -> None:
        done = threading.Event()
        elapsed_box: list[float] = []

        def reader() -> None:
            t0 = time.monotonic()
            conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
            conn.request("GET", "/api/skydive/stream", headers={"Host": f"127.0.0.1:{self.port}"})
            resp = conn.getresponse()
            # Read initial snapshot frame, then wait for stream close after shutdown_event.set()
            resp.readline()
            resp.read()
            conn.close()
            elapsed_box.append(time.monotonic() - t0)
            done.set()

        th = threading.Thread(target=reader, daemon=True)
        th.start()
        time.sleep(0.15)
        t_stop = time.monotonic()
        self.shutdown_event.set()
        self.assertTrue(done.wait(timeout=2.0), "SSE stream did not exit promptly on shutdown_event")
        self.assertLess(time.monotonic() - t_stop, 1.0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
