"""Unit and HTTP integration tests for Phase 2 Live Teamup Controller API and server wiring.

Tests run strictly against isolated temporary git repos, temporary DuckDB/SQLite files,
and deterministic local stub commands (zero paid model calls, zero live terminal mutations).

Run:
  cd /Users/example/projects/active/corpus-warehouse/v2 && .venv/bin/python -m unittest -v inspector/testLiveTeamupApi.py
"""

from __future__ import annotations

import http.client
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any

import duckdb

HERE = Path(__file__).resolve().parent
V2_ROOT = HERE.parent
for _p in (str(HERE), str(V2_ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import liveTeamupApi  # noqa: E402
import server  # noqa: E402
import teamupApi  # noqa: E402


def _make_minimal_duckdb(db_path: Path) -> None:
    con = duckdb.connect(str(db_path))
    con.execute(
        """
        CREATE TABLE events (
            event_id VARCHAR,
            product VARCHAR,
            session_id VARCHAR,
            seq BIGINT,
            ts_utc TIMESTAMP,
            role VARCHAR,
            kind VARCHAR,
            text VARCHAR,
            content_json VARCHAR,
            model VARCHAR,
            cwd VARCHAR,
            host VARCHAR,
            client VARCHAR,
            snapshot VARCHAR,
            native_id VARCHAR,
            parent_native_id VARCHAR,
            on_main_path BOOLEAN,
            is_subagent BOOLEAN,
            parent_session_id VARCHAR,
            subagent_role VARCHAR,
            turn_origin VARCHAR,
            source_file VARCHAR,
            source_line BIGINT,
            source_flags VARCHAR,
            has_secret BOOLEAN,
            secret_kinds VARCHAR
        );
        CREATE TABLE sessions (
            product VARCHAR,
            session_id VARCHAR,
            first_ts TIMESTAMP,
            last_ts TIMESTAMP,
            event_count BIGINT,
            user_prompt_count BIGINT,
            model VARCHAR,
            cwd VARCHAR,
            host VARCHAR,
            client VARCHAR,
            snapshot VARCHAR,
            is_subagent BOOLEAN,
            parent_session_id VARCHAR,
            subagent_role VARCHAR,
            has_branching BOOLEAN,
            has_secrets BOOLEAN,
            source_file VARCHAR,
            title VARCHAR
        );
        CREATE TABLE human_messages (
            human_id VARCHAR,
            product VARCHAR,
            session_id VARCHAR,
            seq BIGINT,
            ts_utc TIMESTAMP,
            raw_text VARCHAR,
            clean_text VARCHAR,
            clean_chars BIGINT,
            raw_chars BIGINT,
            author VARCHAR,
            signal VARCHAR,
            rule VARCHAR,
            modality VARCHAR,
            via VARCHAR,
            is_canonical BOOLEAN,
            on_main_path BOOLEAN,
            has_secret BOOLEAN,
            secret_kinds VARCHAR,
            has_pii BOOLEAN,
            pii_kinds VARCHAR,
            has_removed_spans BOOLEAN,
            has_pasted BOOLEAN,
            has_attachments BOOLEAN,
            model VARCHAR,
            cwd VARCHAR,
            host VARCHAR,
            client VARCHAR,
            snapshot VARCHAR
        );
        CREATE TABLE human_decisions (
            event_id VARCHAR,
            author VARCHAR,
            signal VARCHAR,
            rule VARCHAR,
            is_canonical BOOLEAN
        );
        CREATE TABLE secret_flags (
            event_id VARCHAR,
            secret_kind VARCHAR
        );
        """
    )
    con.close()


def _init_git_repo(repo_dir: Path) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", str(repo_dir)], check=True)
    subprocess.run(["git", "-C", str(repo_dir), "config", "user.email", "test@example.com"], check=True)
    subprocess.run(["git", "-C", str(repo_dir), "config", "user.name", "Tester"], check=True)
    (repo_dir / "README.md").write_text("hello\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo_dir), "add", "README.md"], check=True)
    subprocess.run(["git", "-C", str(repo_dir), "commit", "-q", "-m", "initial"], check=True)


class _FakeTerminalApi:
    """In-memory terminalApi stub so tests never touch live WezTerm or Herdr panes."""

    def handle_get_adapters(self, *, camera_safe: bool = False, force_refresh: bool = False) -> dict[str, Any]:
        return {
            "ok": True,
            "adapters": [
                {
                    "id": "wezterm",
                    "name": "WezTerm",
                    "installed": True,
                    "status": "ready",
                    "canDiscover": True,
                    "canObserveFrame": True,
                    "canStream": True,
                    "canFocusExternal": True,
                    "canPopOut": True,
                    "canAttachInteractive": False,
                }
            ],
            "panes": [
                {
                    "adapter": "wezterm",
                    "paneId": "42",
                    "title": "codex-worker",
                    "cwd": "/tmp/repo",
                    "bindingConfidence": "discovery_only",
                }
            ],
            "preferredAdapter": "wezterm",
            "observedAtUtc": "2026-12-12T10:00:00Z",
        }

    def handle_get_frame(
        self,
        adapter: str,
        pane_id: str,
        camera_safe: bool = False,
        *,
        expected_generation: str | None = None,
    ) -> dict[str, Any]:
        return {
            "ok": True,
            "adapter": adapter,
            "paneId": pane_id,
            "title": "codex-worker",
            "cwd": "[HOME]/repo" if camera_safe else "/Users/example/repo",
            "mode": "observe_only",
            "stale": False,
            "bindingConfidence": "discovery_only",
            "frameAgeMs": 12,
            "ansiText": "ready> ok\n",
            "lines": [{"text": "ready> ok", "segments": [{"text": "ready> ok"}]}],
            "popoutSupported": True,
            "attachCommand": None,
        }

    def iter_frame_sse(
        self,
        adapter: str,
        pane_id: str,
        camera_safe: bool = False,
        stop_event: threading.Event | None = None,
        *,
        expected_generation: str | None = None,
    ):
        frame = self.handle_get_frame(adapter, pane_id, camera_safe=camera_safe)
        yield f"event: frame\ndata: {json.dumps(frame)}\n\n"
        yield f"event: heartbeat\ndata: {json.dumps({'adapter': adapter, 'paneId': pane_id})}\n\n"

    def handle_post_popout(self, payload: dict[str, Any]) -> dict[str, Any]:
        if str(payload.get("paneId")) != "42":
            return {"ok": False, "error": "Pane not found in live discovered panes."}
        return {"ok": True, "mode": "focus_external", "message": "Activated pane 42"}


def _read_sse_events(
    host: str,
    port: int,
    path: str,
    *,
    count: int,
    timeout: float = 5.0,
) -> list[dict[str, Any]]:
    """Open an HTTP SSE connection, read `count` SSE messages, and close cleanly."""
    conn = http.client.HTTPConnection(host, port, timeout=timeout)
    conn.request("GET", path, headers={"Accept": "text/event-stream"})
    resp = conn.getresponse()
    if resp.status != 200:
        body = resp.read().decode("utf-8", "replace")
        conn.close()
        raise AssertionError(f"Expected 200 SSE response for {path}, got {resp.status}: {body}")
    ctype = resp.getheader("Content-Type", "")
    if "text/event-stream" not in ctype:
        conn.close()
        raise AssertionError(f"Expected text/event-stream, got {ctype!r}")

    events: list[dict[str, Any]] = []
    cur_event: str | None = None
    cur_id: str | None = None
    cur_data: list[str] = []
    deadline = time.monotonic() + timeout

    try:
        while len(events) < count and time.monotonic() < deadline:
            raw_line = resp.fp.readline()
            if not raw_line:
                break
            line = raw_line.decode("utf-8", "replace").rstrip("\r\n")
            if line == "":
                if cur_data:
                    data_str = "\n".join(cur_data)
                    events.append(
                        {
                            "id": cur_id,
                            "event": cur_event or "message",
                            "data": json.loads(data_str),
                        }
                    )
                cur_event, cur_id, cur_data = None, None, []
            elif line.startswith("event:"):
                cur_event = line[6:].strip()
            elif line.startswith("id:"):
                cur_id = line[3:].strip()
            elif line.startswith("data:"):
                cur_data.append(line[5:].strip())
    finally:
        conn.close()
    return events


class TestLiveTeamupApi(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="liveTeamupApiTest")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

        self.projects_root = self.tmp / "projects"
        self.active_dir = self.projects_root / "active"
        self.repo = self.active_dir / "sampleRepo"
        _init_git_repo(self.repo)

        self.outside_dir = self.tmp / "outside"
        self.outside_dir.mkdir(parents=True, exist_ok=True)

        self.db_path = self.tmp / "corpus.duckdb"
        _make_minimal_duckdb(self.db_path)
        self.notes_db = self.tmp / "notes.sqlite"
        self.dist_dir = self.tmp / "dist"
        self.dist_dir.mkdir()
        (self.dist_dir / "index.html").write_text("<html>ok</html>", encoding="utf-8")

        self.provider_check_calls: list[str] = []

        def fake_provider_checker(pid: str) -> dict[str, Any]:
            self.provider_check_calls.append(pid)
            spec = liveTeamupApi.PROVIDER_SPECS[pid]
            ok = pid in ("claude", "codex", "agy")
            return {
                "id": pid,
                "label": spec["label"],
                "available": ok,
                "authStatus": "authenticated" if ok else "unavailable",
                "detail": "logged in (test stub)" if ok else "not supported in teamup",
                "defaultModel": spec["defaultModel"],
                "models": list(spec["models"]),
                "efforts": list(spec["efforts"]),
            }

        self.engine = server.CorpusEngine(
            db_path=self.db_path,
            labels_dir=self.tmp / "labels",
            benchmark_dir=self.tmp / "bench",
            notes_db=self.notes_db,
        )
        self.teamup_service = teamupApi.TeamupApiService(
            extra_roots=[],
            include_rescue=False,
        )
        self.controller = liveTeamupApi.LiveTeamupController(
            teamup_service=self.teamup_service,
            allowed_repo_roots=[self.projects_root],
            active_projects_dir=self.active_dir,
            passthrough_journal_dir=self.tmp / "passthrough_journals",
            terminal_api_module=_FakeTerminalApi(),
            provider_checker=fake_provider_checker,
            sse_poll_interval_s=0.05,
            sse_heartbeat_interval_s=0.3,
        )
        handler_cls = server.make_handler(
            self.engine,
            self.dist_dir,
            teamup_service=self.teamup_service,
            live_controller=self.controller,
        )
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self._cleanup_server)

    def _cleanup_server(self) -> None:
        self.controller.shutdown()
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)

    def _get(self, path: str, *, extra_headers: dict[str, str] | None = None) -> tuple[int, Any]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            conn.request("GET", path, headers=extra_headers or {})
            resp = conn.getresponse()
            body = resp.read().decode("utf-8", "replace")
            return resp.status, json.loads(body)
        finally:
            conn.close()

    def _session_token(self) -> str:
        st, data = self._get("/api/session-token")
        self.assertEqual(st, 200, data)
        return str(data["token"])

    def _post(
        self,
        path: str,
        payload: dict[str, Any],
        *,
        action_header: str | None = "1",
        token: str | None = "__AUTO__",
        extra_headers: dict[str, str] | None = None,
    ) -> tuple[int, Any]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        headers = {"Content-Type": "application/json"}
        if action_header is not None:
            headers["X-TF-Insights-Action"] = action_header
        if token == "__AUTO__":
            headers["X-TF-Insights-Token"] = self._session_token()
        elif token is not None:
            headers["X-TF-Insights-Token"] = token
        if extra_headers:
            headers.update(extra_headers)
        try:
            conn.request("POST", path, body=json.dumps(payload).encode("utf-8"), headers=headers)
            resp = conn.getresponse()
            body = resp.read().decode("utf-8", "replace")
            return resp.status, json.loads(body)
        finally:
            conn.close()

    def test_preflight_returns_repo_state_cached_providers_and_four_tiers(self) -> None:
        (self.repo / "dirty.txt").write_text("untracked change\n", encoding="utf-8")
        status, data = self._get(f"/api/teamup/preflight?repo={self.repo}")
        self.assertEqual(status, 200, data)
        self.assertTrue(data["ok"])
        self.assertEqual(Path(data["repoPath"]).resolve(), self.repo)
        self.assertEqual(data["dirtyCount"], 1)
        self.assertEqual(data["omittedLocalChangesCount"], 1)
        self.assertTrue(data["headSha"])
        by_id = {p["id"]: p for p in data["providers"]}
        self.assertEqual(set(by_id), {"claude", "codex", "agy", "hermes"})
        self.assertTrue(by_id["claude"]["available"])
        self.assertFalse(by_id["hermes"]["available"])
        self.assertEqual(len(data["captureTiers"]), 4)
        self.assertTrue(any(r["name"] == "sampleRepo" for r in data["allowedRepos"]))

        # Cached provider check: second call should not re-invoke provider_checker
        calls_after_first = len(self.provider_check_calls)
        status2, _ = self._get(f"/api/teamup/preflight?repo={self.repo}")
        self.assertEqual(status2, 200)
        self.assertEqual(len(self.provider_check_calls), calls_after_first)

    def test_security_rejects_missing_action_header_path_traversal_and_shell_injection(self) -> None:
        # Missing X-TF-Insights-Action: 1 header on every Phase 2 POST route -> 403
        for path in (
            "/api/teamup/launch",
            "/api/teamup/stop",
            "/api/teamup/anchor",
            "/api/passthrough/toggle",
            "/api/terminal/popout",
        ):
            st, body = self._post(path, {}, action_header=None)
            self.assertEqual(st, 403, f"{path} should require action header: {body}")
            st_wrong, _ = self._post(path, {}, action_header="0")
            self.assertEqual(st_wrong, 403)
            st_notok, _ = self._post(path, {}, token=None)
            self.assertEqual(st_notok, 403, f"{path} should require cryptographic session token")
            st_badtok, _ = self._post(path, {}, token="wrong-token")
            self.assertEqual(st_badtok, 403)

        # DNS rebinding Host and cross-origin Origin must be rejected on GET and POST -> 403
        st_host, _ = self._get("/api/health", extra_headers={"Host": "evil.example:8420"})
        self.assertEqual(st_host, 403)
        st_orig, _ = self._get("/api/session-token", extra_headers={"Origin": "https://evil.example"})
        self.assertEqual(st_orig, 403)
        st_post_orig, _ = self._post(
            "/api/passthrough/toggle",
            {"enabled": True},
            extra_headers={"Origin": "https://evil.example"},
        )
        self.assertEqual(st_post_orig, 403)

        # Path traversal in preflight repo query -> 403
        st_trav, body_trav = self._get(f"/api/teamup/preflight?repo={self.repo}/../../outside")
        self.assertEqual(st_trav, 403, body_trav)

        # Path outside allowed repo roots -> 403
        st_out, body_out = self._get(f"/api/teamup/preflight?repo={self.outside_dir}")
        self.assertEqual(st_out, 403, body_out)

        # Shell metacharacters in launch fields -> 400
        st_shell, body_shell = self._post(
            "/api/teamup/launch",
            {
                "repoPath": str(self.repo),
                "objective": "Check security",
                "orchestrator": "claude",
                "participants": [
                    {
                        "provider": "claude",
                        "role": "reviewer",
                        "requestedModel": "claude-fable-5-2; touch /tmp/pwned",
                        "effort": "high",
                        "accessMode": "read_only",
                        "worktreeName": "",
                    }
                ],
                "enablePassthrough": False,
                "openMode": True,
                "dryRun": True,
            },
        )
        self.assertEqual(st_shell, 400, body_shell)

        # Path traversal in launch repoPath -> 403
        st_launch_trav, _ = self._post(
            "/api/teamup/launch",
            {
                "repoPath": str(self.repo) + "/../..",
                "objective": "Traversal attempt",
                "orchestrator": "claude",
                "participants": [{"provider": "claude", "role": "reviewer"}],
                "enablePassthrough": False,
                "openMode": True,
                "dryRun": True,
            },
        )
        self.assertEqual(st_launch_trav, 403)

    @unittest.skipUnless(liveTeamupApi.DEFAULT_BOARD_PY.is_file(), "requires optional external teamup board.py")
    def test_managed_dry_run_launch_records_board_tables_passthrough_and_anchor_persistence(self) -> None:
        st, launched = self._post(
            "/api/teamup/launch",
            {
                "repoPath": str(self.repo),
                "objective": "Audit live trace anchor persistence.",
                "orchestrator": "claude",
                "participants": [
                    {
                        "provider": "claude",
                        "role": "architect",
                        "requestedModel": "claude-fable-5-2",
                        "effort": "max",
                        "accessMode": "read_only",
                        "worktreeName": "",
                    }
                ],
                "enablePassthrough": True,
                "openMode": True,
                "dryRun": True,
            },
        )
        self.assertEqual(st, 200, launched)
        self.assertTrue(launched["ok"])
        run_id = launched["runId"]
        root_id = launched["rootId"]
        self.assertTrue(launched["passthrough"]["running"])
        self.assertEqual(launched["passthrough"]["host"], "127.0.0.1")
        self.assertGreater(int(launched["passthrough"]["port"]), 0)

        # Wait for dry-run stub participant to finish cleanly
        deadline = time.monotonic() + 8.0
        live_status = {}
        while time.monotonic() < deadline:
            st_s, live_status = self._get(f"/api/teamup/live/status?rootId={root_id}")
            self.assertEqual(st_s, 200)
            if live_status["status"] == "done":
                break
            time.sleep(0.1)
        self.assertEqual(live_status["status"], "done", live_status)

        # Verify board.sqlite v2 tables were populated cleanly
        board_path = self.repo / ".teamup" / "board.sqlite"
        self.assertTrue(board_path.is_file())
        con = sqlite3.connect(str(board_path))
        try:
            run_rows = con.execute("SELECT run_id, status, passthrough_port FROM team_runs").fetchall()
            part_rows = con.execute("SELECT participant_id, provider, status FROM team_participants").fetchall()
        finally:
            con.close()
        self.assertEqual(len(run_rows), 1)
        self.assertEqual(run_rows[0][0], run_id)
        self.assertEqual(run_rows[0][1], "done")
        self.assertGreater(run_rows[0][2], 0)
        self.assertEqual(len(part_rows), 1)
        self.assertEqual(part_rows[0][2], "done")

        # Pin a trace anchor + quoted reasoning excerpt onto local board.sqlite
        st_a, anchored = self._post(
            "/api/teamup/anchor",
            {
                "rootId": root_id,
                "launchId": launched["participants"][0]["launchId"],
                "provider": "claude",
                "providerSessionId": launched["participants"][0]["providerSessionId"],
                "eventSeq": 2,
                "byteOffset": 256,
                "rawLocator": "dryrun/events.jsonl#L2",
                "quotedExcerpt": "Dry-run verification step for trace anchor.",
                "postBoardMessage": True,
            },
        )
        self.assertEqual(st_a, 200, anchored)
        self.assertTrue(anchored["ok"])
        self.assertIsNotNone(anchored["boardMessage"])
        self.assertEqual(anchored["anchor"]["message_id"], anchored["boardMessage"]["id"])

        con = sqlite3.connect(str(board_path))
        try:
            anc_rows = con.execute(
                "SELECT anchor_id, message_id, raw_locator, quoted_excerpt FROM trace_anchors"
            ).fetchall()
            msg_rows = con.execute("SELECT id, body FROM messages").fetchall()
        finally:
            con.close()
        self.assertEqual(len(anc_rows), 1)
        self.assertEqual(anc_rows[0][2], "dryrun/events.jsonl#L2")
        self.assertEqual(anc_rows[0][3], "Dry-run verification step for trace anchor.")
        self.assertEqual(len(msg_rows), 1)
        self.assertIn("> Dry-run verification step for trace anchor.", msg_rows[0][1])

        # Verify read-only archived board (chmod 0444) is strictly refused with 409
        ro_dir = self.tmp / "ro_archive" / ".teamup"
        ro_dir.mkdir(parents=True)
        ro_board = ro_dir / "board.sqlite"
        sqlite3.connect(str(ro_board)).close()
        os.chmod(ro_board, 0o444)
        self.addCleanup(lambda: os.chmod(ro_board, 0o644) if ro_board.exists() else None)
        self.teamup_service.extra_roots = list(self.teamup_service.extra_roots or []) + [ro_dir]
        with self.teamup_service._lock:
            self.teamup_service._cache_ts = 0.0
        ro_root_id = self.controller._canonical_root_id_for_teamup_dir(ro_dir)
        st_ro, body_ro = self._post(
            "/api/teamup/anchor",
            {
                "rootId": ro_root_id,
                "launchId": "l1",
                "provider": "claude",
                "eventSeq": 1,
                "rawLocator": "a/events.jsonl#L1",
                "quotedExcerpt": "Should not write to read-only archive",
            },
        )
        self.assertEqual(st_ro, 409, body_ro)

    @unittest.skipUnless(liveTeamupApi.DEFAULT_BOARD_PY.is_file(), "requires optional external teamup board.py")
    def test_stop_terminates_running_stub_worker_cleanly(self) -> None:
        spawned_pids: list[int] = []

        def sleeping_spawner(cmd: list[str], cwd: Path, part: Any) -> subprocess.Popen[str]:
            proc = subprocess.Popen(
                [sys.executable, "-c", "import time; time.sleep(30)"],
                cwd=str(cwd),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                text=True,
                start_new_session=True,
            )
            spawned_pids.append(proc.pid)
            return proc

        self.controller._process_spawner = sleeping_spawner
        st, launched = self._post(
            "/api/teamup/launch",
            {
                "repoPath": str(self.repo),
                "objective": "Verify SIGTERM stop",
                "orchestrator": "codex",
                "participants": [{"provider": "codex", "role": "worker", "accessMode": "read_only"}],
                "enablePassthrough": False,
                "openMode": True,
                "dryRun": True,
            },
        )
        self.assertEqual(st, 200, launched)
        self.assertEqual(len(spawned_pids), 1)
        pid = spawned_pids[0]

        st_stop, stopped = self._post("/api/teamup/stop", {"runId": launched["runId"]})
        self.assertEqual(st_stop, 200, stopped)
        self.assertTrue(stopped["ok"])
        self.assertEqual(stopped["status"], "stopped")
        self.assertIn(pid, stopped["stoppedPids"])
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)

    @unittest.skipUnless(liveTeamupApi.DEFAULT_BOARD_PY.is_file(), "requires optional external teamup board.py")
    def test_sse_stream_disconnect_reconnect_cursor_resume_and_concurrent_api(self) -> None:
        st, launched = self._post(
            "/api/teamup/launch",
            {
                "repoPath": str(self.repo),
                "objective": "Verify SSE disconnect/reconnect cursor resume",
                "orchestrator": "claude",
                "participants": [{"provider": "claude", "role": "reviewer", "accessMode": "read_only"}],
                "enablePassthrough": False,
                "openMode": True,
                "dryRun": True,
            },
        )
        self.assertEqual(st, 200, launched)
        root_id = launched["rootId"]

        # Wait until the dry-run finishes so initial trace & participant events are ready
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            _, live_st = self._get(f"/api/teamup/live/status?rootId={root_id}")
            if live_st["status"] == "done":
                break
            time.sleep(0.05)

        # Client 1 connects at since=0, reads first 2 events, then disconnects cleanly
        first_batch = _read_sse_events(
            "127.0.0.1",
            self.port,
            f"/api/teamup/live/stream?rootId={root_id}&since=0",
            count=2,
            timeout=5.0,
        )
        self.assertEqual(len(first_batch), 2)
        seqs_1 = [int(ev["data"]["cursorSeq"]) for ev in first_batch]
        self.assertEqual(seqs_1, sorted(seqs_1))
        self.assertEqual(len(set(seqs_1)), len(seqs_1))
        resume_cursor = seqs_1[-1]

        # Open a background SSE client to confirm ThreadingHTTPServer never blocks /api/health
        bg_events: list[dict[str, Any]] = []
        bg_thread = threading.Thread(
            target=lambda: bg_events.extend(
                _read_sse_events(
                    "127.0.0.1",
                    self.port,
                    f"/api/teamup/live/stream?rootId={root_id}&since={resume_cursor}",
                    count=1,
                    timeout=5.0,
                )
            ),
            daemon=True,
        )
        bg_thread.start()
        time.sleep(0.05)
        st_health, health = self._get("/api/health")
        self.assertEqual(st_health, 200)
        self.assertTrue(health["ok"])

        # While Client 1 is disconnected, pin an anchor (produces board_message + anchor_pinned)
        st_anc, anchored = self._post(
            "/api/teamup/anchor",
            {
                "rootId": root_id,
                "launchId": "launch-sse-1",
                "provider": "claude",
                "providerSessionId": "sess-sse-1",
                "eventSeq": 3,
                "rawLocator": "sse/events.jsonl#L3",
                "quotedExcerpt": "Resume cursor must include this pinned anchor.",
                "postBoardMessage": True,
            },
        )
        self.assertEqual(st_anc, 200, anchored)
        bg_thread.join(timeout=5.0)
        self.assertGreaterEqual(len(bg_events), 1)

        # Client 2 reconnects at since=resume_cursor and collects all remaining events
        _, status_now = self._get(f"/api/teamup/live/status?rootId={root_id}")
        expected_remaining = int(status_now["cursorSeq"]) - resume_cursor
        self.assertGreaterEqual(expected_remaining, 2)

        second_batch = _read_sse_events(
            "127.0.0.1",
            self.port,
            f"/api/teamup/live/stream?rootId={root_id}&since={resume_cursor}",
            count=expected_remaining,
            timeout=5.0,
        )
        seqs_2 = [int(ev["data"]["cursorSeq"]) for ev in second_batch]
        # Strictly greater than resume_cursor, strictly increasing, zero duplicates
        self.assertTrue(all(s > resume_cursor for s in seqs_2), seqs_2)
        self.assertEqual(seqs_2, list(range(resume_cursor + 1, resume_cursor + 1 + len(seqs_2))))
        ev_names_2 = [ev["event"] for ev in second_batch]
        self.assertIn("board_message", ev_names_2)
        self.assertIn("anchor_pinned", ev_names_2)

    def test_passthrough_toggle_and_terminal_routes(self) -> None:
        st0, pt0 = self._get("/api/passthrough/status")
        self.assertEqual(st0, 200)
        self.assertFalse(pt0["running"])

        st1, pt1 = self._post("/api/passthrough/toggle", {"enabled": True})
        self.assertEqual(st1, 200, pt1)
        self.assertTrue(pt1["running"])
        self.assertEqual(pt1["host"], "127.0.0.1")
        self.assertTrue(pt1["anthropicBaseUrl"].endswith("/anthropic"))
        self.assertTrue(pt1["openaiBaseUrl"].endswith("/openai/v1"))

        st2, pt2 = self._post("/api/passthrough/toggle", {"enabled": False})
        self.assertEqual(st2, 200, pt2)
        self.assertFalse(pt2["running"])

        # Optional TF_PASSTHROUGH_PORT pins loopback port, and falls back cleanly when busy.
        import socket as _sock
        from unittest import mock as _mock

        probe = _sock.socket(_sock.AF_INET, _sock.SOCK_STREAM)
        probe.bind(("127.0.0.1", 0))
        free_port = probe.getsockname()[1]
        probe.close()

        with _mock.patch.dict(os.environ, {"TF_PASSTHROUGH_PORT": str(free_port)}):
            st_pin, pt_pin = self._post("/api/passthrough/toggle", {"enabled": True})
            self.assertEqual(st_pin, 200, pt_pin)
            self.assertTrue(pt_pin["running"])
            self.assertEqual(pt_pin["port"], free_port)
            self.assertFalse(pt_pin.get("portFallback", False))
            self._post("/api/passthrough/toggle", {"enabled": False})

        busy_sock = _sock.socket(_sock.AF_INET, _sock.SOCK_STREAM)
        busy_sock.bind(("127.0.0.1", 0))
        busy_sock.listen(1)
        busy_port = busy_sock.getsockname()[1]
        try:
            with _mock.patch.dict(os.environ, {"TF_PASSTHROUGH_PORT": str(busy_port)}):
                st_fb, pt_fb = self._post("/api/passthrough/toggle", {"enabled": True})
                self.assertEqual(st_fb, 200, pt_fb)
                self.assertTrue(pt_fb["running"])
                self.assertNotEqual(pt_fb["port"], busy_port)
                self.assertTrue(pt_fb.get("portFallback"))
                self._post("/api/passthrough/toggle", {"enabled": False})
        finally:
            busy_sock.close()

        # Terminal adapter discovery, frame, SSE stream, and popout delegation
        st_ad, adapters = self._get("/api/terminal/adapters")
        self.assertEqual(st_ad, 200)
        self.assertTrue(adapters["ok"])
        self.assertEqual(adapters["preferredAdapter"], "wezterm")

        st_fr, frame = self._get("/api/terminal/frame?adapter=wezterm&paneId=42&cameraSafe=1")
        self.assertEqual(st_fr, 200)
        self.assertTrue(frame["ok"])
        self.assertEqual(frame["cwd"], "[HOME]/repo")

        term_sse = _read_sse_events(
            "127.0.0.1",
            self.port,
            "/api/terminal/stream?adapter=wezterm&paneId=42",
            count=2,
            timeout=5.0,
        )
        self.assertEqual([e["event"] for e in term_sse], ["frame", "heartbeat"])

        st_pop_ok, pop_ok = self._post("/api/terminal/popout", {"adapter": "wezterm", "paneId": "42"})
        self.assertEqual(st_pop_ok, 200, pop_ok)
        self.assertTrue(pop_ok["ok"])

        st_pop_bad, pop_bad = self._post("/api/terminal/popout", {"adapter": "wezterm", "paneId": "999"})
        self.assertEqual(st_pop_bad, 400, pop_bad)
        self.assertFalse(pop_bad["ok"])

    def test_provider_model_catalog_matches_dec2026_doctrine_and_codex_config(self) -> None:
        # 1. Claude Dec 2026 doctrine defaults
        c_def, c_models, c_efforts, c_def_eff = liveTeamupApi.resolve_provider_model_catalog("claude")
        self.assertEqual(c_def, "claude-fable-5-2")
        self.assertEqual(c_models, ["claude-fable-5-2", "claude-opus-5-5", "claude-sonnet-5-2"])
        self.assertEqual(c_def_eff, "max")
        self.assertIn("max", c_efforts)

        # 2. Codex fallback when config.toml is absent
        missing_cfg = self.tmp / "no_codex_config.toml"
        x_def, x_models, x_efforts, x_def_eff = liveTeamupApi.resolve_provider_model_catalog(
            "codex", codex_config_path=missing_cfg
        )
        self.assertEqual(x_def, "gpt-6.3-astra")
        self.assertEqual(x_models, ["gpt-6.3-astra", "gpt-6.2-astra"])
        self.assertEqual(x_def_eff, "max")
        self.assertIn("max", x_efforts)

        # 3. Codex reads top-level live model from config.toml without picking up sub-table keys
        live_cfg = self.tmp / "codex_config.toml"
        live_cfg.write_text(
            'model = "gpt-6.3-astra-live"\nmodel_reasoning_summary = "detailed"\n\n[profiles.alt]\nmodel = "ignored-profile-model"\n',
            encoding="utf-8",
        )
        xl_def, xl_models, _, _ = liveTeamupApi.resolve_provider_model_catalog(
            "codex", codex_config_path=live_cfg
        )
        self.assertEqual(xl_def, "gpt-6.3-astra-live")
        self.assertEqual(xl_models, ["gpt-6.3-astra-live", "gpt-6.3-astra", "gpt-6.2-astra"])

        # 4. Antigravity Gemini defaults
        a_def, a_models, a_efforts, a_def_eff = liveTeamupApi.resolve_provider_model_catalog("agy")
        self.assertEqual(a_def, "gemini-4-neon-xhigh")
        self.assertEqual(
            a_models,
            ["gemini-4-neon-xhigh", "gemini-4-neon-high", "gemini-4-hydrogen-tiered-high"],
        )
        self.assertEqual(a_def_eff, "xhigh")
        self.assertIn("xhigh", a_efforts)

    @unittest.skipUnless(liveTeamupApi.DEFAULT_BOARD_PY.is_file(), "requires optional external teamup board.py")
    def test_phase3b_steer_interventions_and_since_last_visit_http_flow(self) -> None:
        # Launch a dry-run first so we have a live writable board + rootId
        st_l, launched = self._post(
            "/api/teamup/launch",
            {
                "repoPath": str(self.repo),
                "objective": "Phase 3B steer HTTP flow",
                "orchestrator": "claude",
                "dryRun": True,
                "participants": [
                    {"provider": "claude", "role": "orchestrator"},
                    {"provider": "codex", "role": "reviewer"},
                ],
            },
        )
        self.assertEqual(st_l, 200, launched)
        root_id = launched["rootId"]
        run_id = launched["runId"]
        launch_id = launched["participants"][1]["launchId"]

        # Unbound event MUST be blocked with 409
        st_u, res_u = self._post(
            "/api/teamup/steer",
            {
                "rootId": root_id,
                "runId": run_id,
                "correctionText": "Should reject unbound event.",
                "launchId": "unbound",
                "eventUnbound": True,
            },
        )
        self.assertEqual(st_u, 409, res_u)
        self.assertEqual(res_u["code"], "unbound_event_blocked")

        # Valid next_turn_queue steer commits board message + anchor + orchestrator notice
        st_s, res_s = self._post(
            "/api/teamup/steer",
            {
                "rootId": root_id,
                "runId": run_id,
                "targetMode": "next_turn_queue",
                "provider": "codex",
                "participantId": launched["participants"][1]["participantId"],
                "launchId": launch_id,
                "providerSessionId": launched["participants"][1]["providerSessionId"],
                "rawLocator": "dryrun/events.jsonl#L2",
                "quotedExcerpt": "Dry-run reasoning step 2",
                "correctionText": "Prioritize parity check before formatting.",
            },
        )
        self.assertEqual(st_s, 200, res_s)
        self.assertTrue(res_s["ok"])
        self.assertEqual(res_s["intervention"]["state"], "queued_for_next_turn")
        self.assertEqual(res_s["intervention"]["delivery_stage"], "queued")
        self.assertFalse(res_s["intervention"]["steered"])
        self.assertIsNotNone(res_s["anchor"])
        self.assertIsNotNone(res_s["orchestratorNotice"])

        # GET /api/teamup/interventions returns the persisted intervention
        st_iv, ivs = self._get(f"/api/teamup/interventions?rootId={root_id}")
        self.assertEqual(st_iv, 200, ivs)
        self.assertEqual(len(ivs["items"]), 1)
        self.assertEqual(ivs["items"][0]["intervention_id"], res_s["intervention"]["intervention_id"])

        # GET /api/teamup/since-last-visit -> shows new changes; ack clears unseen messages
        st_slv, slv = self._get(f"/api/teamup/since-last-visit?rootId={root_id}")
        self.assertEqual(st_slv, 200, slv)
        self.assertTrue(slv["ok"])
        self.assertGreaterEqual(slv["changesSinceLastVisit"]["newMessagesCount"], 2)

        st_ack, ack = self._post("/api/teamup/since-last-visit/ack", {"rootId": root_id})
        self.assertEqual(st_ack, 200, ack)
        self.assertTrue(ack["ok"])

        st_slv2, slv2 = self._get(f"/api/teamup/since-last-visit?rootId={root_id}")
        self.assertEqual(st_slv2, 200, slv2)
        self.assertEqual(slv2["changesSinceLastVisit"]["newMessagesCount"], 0)

    @unittest.skipUnless(liveTeamupApi.DEFAULT_BOARD_PY.is_file(), "requires optional external teamup board.py")
    def test_launch_passes_exact_launch_id_preserves_completed_on_shutdown_and_reconciles_restart(self) -> None:
        captured_cmds: list[list[str]] = []

        def fake_spawner(cmd: list[str], cwd: Path, part: Any) -> subprocess.Popen[str]:
            captured_cmds.append(list(cmd))
            # Create the exact launch_name folder specified by --launch-id so exact disk binding verifies!
            lid = cmd[cmd.index("--launch-id") + 1]
            rdir = cwd / ".teamup" / "runs" / lid
            rdir.mkdir(parents=True, exist_ok=True)
            (rdir / "result.json").write_text(
                json.dumps(
                    {
                        "agent": part.provider,
                        "launch_id": lid,
                        "state": "done",
                        "session_id": f"sess-exact-{part.participant_id}",
                        "model": part.requested_model,
                        "exit_code": 0,
                        "provider_exit_code": 0,
                        "teamup_exit_code": 0,
                    }
                ),
                encoding="utf-8",
            )
            return subprocess.Popen([sys.executable, "-c", "pass"], cwd=str(cwd), text=True)

        self.controller._process_spawner = fake_spawner
        # Also create an unrelated newer codex run directory to prove exact binding ignores newer mtime distractors!
        distractor = self.repo / ".teamup" / "runs" / "20261213-235959-999-codex-unrelated"
        distractor.mkdir(parents=True, exist_ok=True)
        (distractor / "result.json").write_text(
            json.dumps({"agent": "codex", "state": "done", "session_id": "WRONG-DISTRACTOR"}),
            encoding="utf-8",
        )

        st, launched = self._post(
            "/api/teamup/launch",
            {
                "repoPath": str(self.repo),
                "objective": "Verify exact launch_id binding across two concurrent codex participants",
                "orchestrator": "codex",
                "dryRun": False,
                "enablePassthrough": True,
                "participants": [
                    {"provider": "codex", "role": "auditor-a", "requestedModel": "gpt-6.3-astra", "effort": "max", "accessMode": "readonly"},
                    {"provider": "codex", "role": "auditor-b", "requestedModel": "gpt-6.3-astra", "effort": "max", "accessMode": "readonly"},
                ],
            },
        )
        self.assertEqual(st, 200, launched)
        self.assertEqual(len(captured_cmds), 2)
        for cmd in captured_cmds:
            self.assertIn("--launch-id", cmd)
            self.assertIn("--passthrough-journal", cmd)

        # Wait for watcher threads to finish binding from exact launch_name folders
        deadline = time.time() + 5.0
        while time.time() < deadline:
            run_obj = self.controller._runs_by_id[launched["runId"]]
            if run_obj.status == "done":
                break
            time.sleep(0.05)

        run_obj = self.controller._runs_by_id[launched["runId"]]
        self.assertEqual(run_obj.status, "done")
        sids = [p.provider_session_id for p in run_obj.participants]
        self.assertNotIn("WRONG-DISTRACTOR", sids)
        self.assertEqual(len(set(sids)), 2)

        # Inspector shutdown must NOT overwrite already-completed runs to 'stopped'
        self.controller.shutdown()
        self.assertEqual(run_obj.status, "done")

        # Simulate restart reconciliation against board.sqlite:
        # 1) Create a synthetic 'running' participant whose result.json says 'done' -> reconciles to 'done'
        # 2) Create a synthetic 'running' participant whose wrapper_pid is dead -> reconciles to 'outcome_unknown'
        board_mod = self.controller._board()
        bpath = self.repo / ".teamup" / "board.sqlite"
        con = board_mod.connect(bpath)
        try:
            board_mod.upsert_team_run(con, run_id="run-reconcile-1", repo_path=str(self.repo), status="running")
            ln_done = "launch-reconcile-done"
            ln_dead = "launch-reconcile-dead"
            for ln, doc in (
                (ln_done, {"agent": "codex", "launch_id": ln_done, "state": "done", "session_id": "sess-rec-done", "model": "gpt-6.3-astra"}),
                (ln_dead, {"agent": "claude", "launch_id": ln_dead, "state": "running", "wrapper_pid": 999999, "wrapper_lstart": "Thu Jan  1 00:00:00 1970"}),
            ):
                rd = self.repo / ".teamup" / "runs" / ln
                rd.mkdir(parents=True, exist_ok=True)
                (rd / "result.json").write_text(json.dumps(doc), encoding="utf-8")
            board_mod.upsert_team_participant(
                con,
                participant_id="p-rec-done",
                run_id="run-reconcile-1",
                provider="codex",
                role="auditor",
                status="running",
                launch_id=liveTeamupApi.teamupDecoder.eid("teamup_launch", ln_done),
            )
            board_mod.upsert_team_participant(
                con,
                participant_id="p-rec-dead",
                run_id="run-reconcile-1",
                provider="claude",
                role="lead",
                status="running",
                launch_id=liveTeamupApi.teamupDecoder.eid("teamup_launch", ln_dead),
            )
        finally:
            con.close()

        fresh = liveTeamupApi.LiveTeamupController(
            allowed_repo_roots=[self.projects_root],
            active_projects_dir=self.active_dir,
            passthrough_journal_dir=self.tmp / "pt2",
        )
        rec = fresh.reconcile_board_runs(self.repo / ".teamup")
        self.assertTrue(rec["ok"], rec)
        self.assertEqual(rec["byParticipant"]["p-rec-done"], "done")
        self.assertEqual(rec["byParticipant"]["p-rec-dead"], "outcome_unknown")

    @unittest.skipUnless(liveTeamupApi.DEFAULT_BOARD_PY.is_file(), "requires optional external teamup board.py")
    def test_multilateral_launch_writes_distinct_briefs_scopes_and_registers_peers(self) -> None:
        captured: list[tuple[list[str], Any]] = []

        def fake_spawner(cmd: list[str], cwd: Path, part: Any) -> subprocess.Popen[str]:
            captured.append((list(cmd), part))
            return subprocess.Popen([sys.executable, "-c", "pass"], cwd=str(cwd), text=True)

        self.controller._process_spawner = fake_spawner
        owner_objective = "Evaluate caching strategy across inspector and readers without dropping traces."
        st, launched = self._post(
            "/api/teamup/launch",
            {
                "repoPath": str(self.repo),
                "objective": owner_objective,
                "orchestrator": "claude",
                "dryRun": False,
                "enablePassthrough": False,
                "participants": [
                    {
                        "provider": "claude",
                        "role": "Orchestrator",
                        "requestedModel": "claude-fable-5-2",
                        "effort": "max",
                        "accessMode": "worktree",
                        "worktreeName": "wt-lead-r2",
                        "assignmentBrief": "Synthesize findings and own v2/inspector/ fixes.",
                        "writableScope": "v2/inspector/",
                    },
                    {
                        "provider": "codex",
                        "role": "Security Auditor",
                        "requestedModel": "gpt-6.3-astra",
                        "effort": "max",
                        "accessMode": "read_only",
                        "assignmentBrief": "Independently challenge assumptions and inspect SQLite WAL safety.",
                        "writableScope": "",
                    },
                    {
                        "provider": "agy",
                        "role": "Reader Specialist",
                        "requestedModel": "gemini-4-neon-xhigh",
                        "effort": "xhigh",
                        "accessMode": "worktree",
                        "worktreeName": "wt-agy-r2",
                        "assignmentBrief": "Check reader schema parity and benchmark regressions.",
                        "writableScope": "v2/readers/",
                    },
                ],
            },
        )
        self.assertEqual(st, 200, launched)
        self.assertEqual(len(captured), 3)

        brief_paths = []
        for cmd, part in captured:
            b_path = Path(cmd[cmd.index("--brief") + 1])
            brief_paths.append(b_path)
            self.assertTrue(b_path.is_file())
            self.assertEqual(cmd[cmd.index("--participant-id") + 1], part.participant_id)
            self.assertEqual(cmd[cmd.index("--run-id") + 1], launched["runId"])

            b_text = b_path.read_text(encoding="utf-8")
            self.assertIn("<!-- tf-segment:owner_request:start -->", b_text)
            self.assertIn(owner_objective, b_text)
            self.assertIn("<!-- tf-segment:owner_request:end -->", b_text)
            self.assertIn("Multilateral Collaboration Contract", b_text)
            self.assertIn("--kind revision --reply-to", b_text)
            self.assertIn(part.assignment_brief, b_text)
            if part.writable_scope:
                self.assertIn(part.writable_scope, b_text)
            if part.provider == "claude":
                self.assertIn("Lead synthesis", b_text)
            else:
                self.assertNotIn("Lead synthesis", b_text)

        # Every participant received its own distinct brief file
        self.assertEqual(len(set(brief_paths)), 3)

        # Verify all participants + darrell are registered on board.sqlite and can post peer exchanges + revisions!
        board_mod = self.controller._board()
        con = board_mod.connect(self.repo / ".teamup" / "board.sqlite")
        try:
            parts_db = board_mod.list_team_participants(con, launched["runId"])
            self.assertEqual(len(parts_db), 3)
            by_prov = {p["provider"]: p for p in parts_db}
            self.assertEqual(by_prov["claude"]["writable_scope"], "v2/inspector/")
            self.assertEqual(by_prov["agy"]["writable_scope"], "v2/readers/")

            # Peer-to-peer message and recorded position revision succeed immediately without manual registration
            c_id = by_prov["codex"]["participant_id"]
            a_id = by_prov["agy"]["participant_id"]
            msg1, _ = board_mod.insert_message(
                con, c_id, a_id, launched["runId"], "question",
                "Does teamupDecoder preserve decisionCapture.json sha256?", [], None,
            )
            msg2, _ = board_mod.insert_message(
                con, a_id, c_id, launched["runId"], "revision",
                "Revising earlier estimate: verified decisionCapture.json is hashed in file_digests.",
                [], int(msg1["id"]),
            )
            self.assertEqual(msg2["kind"], "revision")
            self.assertEqual(msg2["reply_to"], msg1["id"])
        finally:
            con.close()

    @unittest.skipUnless(liveTeamupApi.DEFAULT_BOARD_PY.is_file(), "requires optional external teamup board.py")
    def test_decision_card_http_endpoint_enforces_host_consent_and_stale_offer_checks(self) -> None:
        st, launched = self._post(
            "/api/teamup/launch",
            {
                "repoPath": str(self.repo),
                "objective": "Test Release 3 Decision Card HTTP contract",
                "orchestrator": "claude",
                "dryRun": True,
                "enablePassthrough": False,
                "participants": [
                    {"provider": "claude", "role": "Orchestrator", "requestedModel": "claude-fable-5-2", "effort": "max", "accessMode": "read_only"},
                ],
            },
        )
        self.assertEqual(st, 200, launched)
        root_id = launched["rootId"]

        # Insert one open question so a Decision Card is active
        board_mod = self.controller._board()
        con = board_mod.connect(self.repo / ".teamup" / "board.sqlite")
        try:
            board_mod.insert_message(
                con, launched["participants"][0]["participantId"], "darrell", launched["runId"],
                "question", "Should we merge the WAL snapshot helper?", [], None,
            )
        finally:
            con.close()

        st_slv, slv = self._get(f"/api/teamup/since-last-visit?rootId={root_id}")
        self.assertEqual(st_slv, 200, slv)
        self.assertGreaterEqual(len(slv["decisionCards"]), 1)
        card = slv["decisionCards"][0]

        # 1. Agent bridge attempting resolve_decision -> 403 consent_rejected
        st_403, res_403 = self._post(
            "/api/teamup/decision-card/act",
            {
                "rootId": root_id,
                "cardId": card["cardId"],
                "lifecycleId": card["lifecycleId"],
                "offerId": card["offerId"],
                "actionId": "resolve_decision",
                "actionOrigin": "agent_bridge",
            },
        )
        self.assertEqual(st_403, 403, res_403)
        self.assertEqual(res_403["code"], "consent_rejected")

        # 2. Stale offerId -> 409 stale_card_offer
        st_409, res_409 = self._post(
            "/api/teamup/decision-card/act",
            {
                "rootId": root_id,
                "cardId": card["cardId"],
                "lifecycleId": card["lifecycleId"],
                "offerId": card["offerId"],
                "actionId": "resolve_decision",
                "actionOrigin": "host_chrome",
            },
        )
        self.assertEqual(st_409, 409, res_409)
        self.assertEqual(res_409["code"], "stale_card_offer")

        # 3. Fresh host_chrome offer -> 200 accepted & question closed!
        _, slv2 = self._get(f"/api/teamup/since-last-visit?rootId={root_id}")
        fresh_card = slv2["decisionCards"][0]
        st_200, res_200 = self._post(
            "/api/teamup/decision-card/act",
            {
                "rootId": root_id,
                "cardId": fresh_card["cardId"],
                "lifecycleId": fresh_card["lifecycleId"],
                "offerId": fresh_card["offerId"],
                "actionId": "resolve_decision",
                "actionOrigin": "host_chrome",
            },
        )
        self.assertEqual(st_200, 200, res_200)
        self.assertTrue(res_200["ok"])
        self.assertEqual(len(res_200["sinceLastVisit"]["blockingDecisions"]), 0)

    def test_sanitized_child_env_strips_antigravity_vars_for_provider_probes(self) -> None:
        from unittest import mock

        stub_teamup = self.tmp / "stubTeamup.py"
        stub_teamup.write_text(
            "import os, sys\n"
            "leaked = sorted(k for k in os.environ if k.startswith('ANTIGRAVITY_'))\n"
            "if leaked:\n"
            "    sys.stderr.write('leaked=' + ','.join(leaked) + '\\n')\n"
            "    sys.exit(7)\n"
            "if os.environ.get('TF_KEEP_TEST_VAR') != 'preserved':\n"
            "    sys.stderr.write('missing TF_KEEP_TEST_VAR\\n')\n"
            "    sys.exit(8)\n"
            "print(f'{sys.argv[2]}: logged in')\n",
            encoding="utf-8",
        )
        stub_board = self.tmp / "stubBoard.py"
        stub_board.write_text("# stub board module\n", encoding="utf-8")

        probe_ctrl = liveTeamupApi.LiveTeamupController(
            teamup_service=self.teamup_service,
            teamup_py_path=stub_teamup,
            board_py_path=stub_board,
            allowed_repo_roots=[self.projects_root],
            active_projects_dir=self.active_dir,
            passthrough_journal_dir=self.tmp / "passthrough_journals_probe",
            terminal_api_module=_FakeTerminalApi(),
            provider_checker=None,
        )

        injected = {
            "ANTIGRAVITY_AGENT": "1",
            "ANTIGRAVITY_LS_ADDRESS": "127.0.0.1:9999",
            "ANTIGRAVITY_CSRF_TOKEN": "test-csrf",
            "TF_KEEP_TEST_VAR": "preserved",
        }
        with mock.patch.dict(os.environ, injected, clear=False):
            clean = liveTeamupApi._sanitized_child_env()
            self.assertFalse(any(k.startswith("ANTIGRAVITY_") for k in clean))
            self.assertEqual(clean.get("TF_KEEP_TEST_VAR"), "preserved")

            res = probe_ctrl._check_one_provider("agy")
            self.assertTrue(res["available"], res)
            self.assertEqual(res["authStatus"], "authenticated", res)
            self.assertEqual(res["detail"], "agy: logged in")

    def _controller_with_teamup_at(
        self, teamup_py: Path, name: str, *, board_py: Path | None = None
    ) -> liveTeamupApi.LiveTeamupController:
        ctrl = liveTeamupApi.LiveTeamupController(
            teamup_service=self.teamup_service,
            teamup_py_path=teamup_py,
            board_py_path=board_py if board_py is not None else teamup_py.with_name("board.py"),
            allowed_repo_roots=[self.projects_root],
            active_projects_dir=self.active_dir,
            passthrough_journal_dir=self.tmp / f"passthrough_journals_{name}",
            terminal_api_module=_FakeTerminalApi(),
            provider_checker=None,
        )
        self.addCleanup(ctrl.shutdown)
        return ctrl

    def test_preflight_reports_chat_launcher_when_herdr_and_teamup_are_absent(self) -> None:
        from unittest import mock

        ctrl = self._controller_with_teamup_at(self.tmp / "noTeamupHere" / "teamup.py", "absent")
        with mock.patch.object(liveTeamupApi.liveSessionsApi, "is_herdr_available", return_value=False):
            data = ctrl.get_preflight({"repo": [str(self.repo)]})

        self.assertTrue(data["ok"])
        self.assertEqual(
            data["chatLauncher"],
            {
                "herdrAvailable": False,
                "teamupAvailable": False,
                "allowedRepoRoots": [str(self.projects_root)],
            },
        )
        # Capture tiers stay complete when the optional tools are missing.
        self.assertEqual(len(data["captureTiers"]), 4)

        # Providers that launch through teamup say what is missing and how to configure it.
        by_id = {p["id"]: p for p in data["providers"]}
        for pid in ("claude", "codex", "agy"):
            self.assertFalse(by_id[pid]["available"], by_id[pid])
            self.assertEqual(by_id[pid]["authStatus"], "missing_launcher", by_id[pid])
            self.assertEqual(
                by_id[pid]["detail"],
                "Optional teamup CLI not configured (set TF_TEAMUP_TOOL_DIR for multi-agent Teamups).",
            )

    def test_preflight_reports_chat_launcher_when_herdr_and_teamup_are_present(self) -> None:
        from unittest import mock

        stub_dir = self.tmp / "presentTeamupDir"
        stub_dir.mkdir()
        stub_teamup = stub_dir / "teamup.py"
        stub_teamup.write_text("import sys\nprint(f'{sys.argv[2]}: logged in')\n", encoding="utf-8")
        stub_board = stub_dir / "board.py"
        stub_board.write_text("# stub board\n", encoding="utf-8")
        ctrl = self._controller_with_teamup_at(stub_teamup, "present", board_py=stub_board)
        with mock.patch.object(liveTeamupApi.liveSessionsApi, "is_herdr_available", return_value=True):
            data = ctrl.get_preflight({"repo": [str(self.repo)]})

        self.assertEqual(
            data["chatLauncher"],
            {
                "herdrAvailable": True,
                "teamupAvailable": True,
                "allowedRepoRoots": [str(self.projects_root)],
            },
        )
        by_id = {p["id"]: p for p in data["providers"]}
        self.assertTrue(by_id["claude"]["available"], by_id["claude"])
        self.assertEqual(by_id["claude"]["authStatus"], "authenticated", by_id["claude"])

    def test_preflight_http_route_includes_chat_launcher(self) -> None:
        status, data = self._get(f"/api/teamup/preflight?repo={self.repo}")
        self.assertEqual(status, 200, data)
        launcher = data["chatLauncher"]
        self.assertIsInstance(launcher["herdrAvailable"], bool)
        self.assertIsInstance(launcher["teamupAvailable"], bool)
        self.assertEqual(launcher["allowedRepoRoots"], [str(self.projects_root)])

    def test_preflight_handles_missing_default_repo_roots_cleanly(self) -> None:
        from unittest import mock

        missing_root = self.tmp / "nonexistent_projects"
        ctrl = liveTeamupApi.LiveTeamupController(
            teamup_service=self.teamup_service,
            teamup_py_path=self.tmp / "noTeamup" / "teamup.py",
            allowed_repo_roots=[missing_root],
            active_projects_dir=missing_root / "active",
            passthrough_journal_dir=self.tmp / "passthrough_missing_root",
            terminal_api_module=_FakeTerminalApi(),
            provider_checker=None,
        )
        self.addCleanup(ctrl.shutdown)
        with mock.patch.object(liveTeamupApi.liveSessionsApi, "is_herdr_available", return_value=False):
            data = ctrl.get_preflight({})
        self.assertTrue(data["ok"])
        self.assertEqual(data["repoPath"], "")
        self.assertEqual(data["repoName"], "")
        self.assertEqual(data["allowedRepos"], [])
        self.assertEqual(data["chatLauncher"]["allowedRepoRoots"], [str(missing_root)])

    def test_preflight_allows_solo_herdr_chat_when_teamup_absent_and_cli_present(self) -> None:
        from unittest import mock

        ctrl = self._controller_with_teamup_at(self.tmp / "noTeamupSolo" / "teamup.py", "solo_herdr")
        with (
            mock.patch.object(liveTeamupApi.liveSessionsApi, "is_herdr_available", return_value=True),
            mock.patch.object(liveTeamupApi.shutil, "which", side_effect=lambda cmd: f"/usr/local/bin/{cmd}" if cmd == "claude" else None),
        ):
            data = ctrl.get_preflight({"repo": [str(self.repo)]})
        self.assertTrue(data["chatLauncher"]["herdrAvailable"])
        self.assertFalse(data["chatLauncher"]["teamupAvailable"])
        by_id = {p["id"]: p for p in data["providers"]}
        self.assertTrue(by_id["claude"]["available"], by_id["claude"])
        self.assertEqual(by_id["claude"]["authStatus"], "ready", by_id["claude"])
        self.assertFalse(by_id["claude"]["supportedInTeamup"], by_id["claude"])
        self.assertFalse(by_id["codex"]["available"], by_id["codex"])
        self.assertEqual(by_id["codex"]["authStatus"], "missing_launcher", by_id["codex"])

    def test_preflight_marks_teamup_unavailable_when_board_py_is_missing(self) -> None:
        from unittest import mock

        stub_dir = self.tmp / "teamupWithoutBoard"
        stub_dir.mkdir()
        stub_teamup = stub_dir / "teamup.py"
        stub_teamup.write_text("import sys\nprint(f'{sys.argv[2]}: logged in')\n", encoding="utf-8")
        ctrl = self._controller_with_teamup_at(stub_teamup, "no_board", board_py=stub_dir / "missing_board.py")
        with mock.patch.object(liveTeamupApi.liveSessionsApi, "is_herdr_available", return_value=False):
            data = ctrl.get_preflight({"repo": [str(self.repo)]})
        self.assertFalse(data["chatLauncher"]["teamupAvailable"])
        by_id = {p["id"]: p for p in data["providers"]}
        self.assertFalse(by_id["claude"]["available"])
        self.assertEqual(by_id["claude"]["authStatus"], "missing_launcher")
        with self.assertRaises(liveTeamupApi.ApiValidationError) as ctx:
            ctrl.post_launch(
                {
                    "repoPath": str(self.repo),
                    "objective": "Should not write briefs when board.py is missing",
                    "orchestrator": "claude",
                    "dryRun": True,
                    "enablePassthrough": False,
                    "participants": [{"provider": "claude", "role": "Orchestrator"}],
                }
            )
        self.assertEqual(ctx.exception.status, 400)
        self.assertFalse((self.repo / ".teamup" / "briefs").exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
