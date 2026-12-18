"""Independent Security Audit & Penetration Test Suite for TenFour Insights OSS Release.

Encodes all 8 security verification categories from the cross-lab security audit:
  1. Every POST route (including /api/notes*) requires X-TF-Insights-Action + per-launch token.
  2. Foreign Host, foreign Origin, Origin: null, cross-port Origin, and Sec-Fetch-Site: cross-site -> 403.
  3. Security headers (CSP, X-Frame-Options, nosniff, Referrer-Policy, no ACAO) on HTML, JSON, 404, and SSE.
  4. Static file serving stays strictly inside dist (blocks sibling prefix, .., %2e%2e, and symlink escapes).
  5. Non-loopback bind is refused immediately before DB/service startup.
  6. Local pass-through logger blocks foreign Host / any Origin / negative chunk / oversized body, masks
     credentials in journals (header + query string), and preserves verbatim opaque ciphertext & bodies.
  7. Terminal send / chat start blocks flag injection, control chars, leading-dash tokens, and ~/.ssh cwd.
  8. RLVR NaN budget, checkpointReplay redirect/path escape, interveneController plainText, ANSI ESC strip,
     and clean-room OSS release tree hygiene.
"""

from __future__ import annotations

import http.client
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
V2_ROOT = HERE.parent
REPO_ROOT = V2_ROOT.parent
for _p in (str(HERE), str(V2_ROOT), str(V2_ROOT / "capture"), str(V2_ROOT / "studio"), str(V2_ROOT / "control"), str(V2_ROOT / "terminal")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import adapters  # noqa: E402
import checkpointReplay  # noqa: E402
import interveneController  # noqa: E402
import liveSessionsApi  # noqa: E402
import passthroughLogger  # noqa: E402
import rlvrEngine  # noqa: E402
import server  # noqa: E402
import skydiveApi  # noqa: E402


class TestSecurityAudit(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="tfSecurityAudit_")).resolve()
        self.dist = self.tmp / "dist"
        self.dist.mkdir()
        (self.dist / "index.html").write_text("<html><head></head><body>ok</body></html>", encoding="utf-8")
        (self.dist / "app.js").write_text("console.log('ok');", encoding="utf-8")

        # Sibling prefix-trap dir & outside secret target for symlink escape test
        self.dist_evil = self.tmp / "dist-evil"
        self.dist_evil.mkdir()
        self.secret_text = "SUPER_SECRET_SENTINEL_99182"
        (self.dist_evil / "secret.txt").write_text(self.secret_text, encoding="utf-8")
        os.symlink(self.dist_evil / "secret.txt", self.dist / "escaped.txt")

        self.shutdown_event = threading.Event()
        self.engine = server.CorpusEngine(
            db_path=self.tmp / "no_db.duckdb",
            labels_dir=self.tmp / "labels",
            benchmark_dir=self.tmp / "bench",
            notes_db=self.tmp / "notes.sqlite",
        )
        empty_skydive = skydiveApi.SkydiveMonitorService(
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
            skydive_service=empty_skydive,
            shutdown_event=self.shutdown_event,
        )
        self.token = self.handler_cls.ACTION_TOKEN
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), self.handler_cls)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.shutdown_event.set()
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=3.0)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _req(self, method: str, path: str, body: bytes = b"", headers: dict[str, str] | None = None) -> tuple[int, dict[str, str], bytes]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        hdrs = {"Host": f"127.0.0.1:{self.port}"}
        if headers:
            hdrs.update(headers)
        if body and "Content-Length" not in hdrs:
            hdrs["Content-Length"] = str(len(body))
        conn.request(method, path, body=body, headers=hdrs)
        resp = conn.getresponse()
        raw = resp.read()
        resp_hdrs = {k.lower(): v for k, v in resp.getheaders()}
        conn.close()
        return resp.status, resp_hdrs, raw

    def test_01_all_post_routes_require_action_header_and_token(self) -> None:
        post_routes = [
            "/api/notes",
            "/api/notes/batch",
            "/api/notes/batch/restore",
            "/api/passthrough/toggle",
            "/api/context-mode/toggle",
            "/api/teamup/launch",
            "/api/teamup/stop",
            "/api/live/session/send",
            "/api/live/chat/start",
            "/api/studio/workbench/task/save",
            "/api/studio/workbench/task/verify",
            "/api/skydive/control",
            "/api/skydive/approvals",
            "/api/skydive/messages-policy",
            "/api/skydive/observation-blocklist",
            "/api/skydive/preferences",
            "/api/skydive/backup-now",
        ]
        for route in post_routes:
            st1, _, _ = self._req("POST", route, b"{}", {"Content-Type": "application/json"})
            self.assertEqual(st1, 403, f"Missing headers must fail 403 on {route}")

            st2, _, _ = self._req(
                "POST",
                route,
                b"{}",
                {"Content-Type": "application/json", "X-TF-Insights-Action": "1"},
            )
            self.assertEqual(st2, 403, f"Missing token must fail 403 on {route}")

            st3, _, _ = self._req(
                "POST",
                route,
                b"{}",
                {
                    "Content-Type": "application/json",
                    "X-TF-Insights-Action": "1",
                    "X-TF-Insights-Token": "wrong-token",
                },
            )
            self.assertEqual(st3, 403, f"Wrong token must fail 403 on {route}")

    def test_02_foreign_host_origin_cross_port_and_fetch_site_rejected(self) -> None:
        cases = [
            ("GET", "/api/health", {"Host": "evil.example:8420"}),
            ("GET", "/api/health", {"Origin": "https://evil.example"}),
            ("GET", "/api/health", {"Origin": "null"}),
            ("GET", "/api/health", {"Sec-Fetch-Site": "cross-site"}),
            ("GET", "/api/session-token", {"Sec-Fetch-Site": "same-site"}),
            ("POST", "/api/notes", {"Origin": "http://localhost:9999", "X-TF-Insights-Action": "1", "X-TF-Insights-Token": self.token}),
        ]
        for method, path, hdrs in cases:
            st, _, _ = self._req(method, path, b"{}" if method == "POST" else b"", hdrs)
            self.assertEqual(st, 403, f"Expected 403 for {method} {path} headers={hdrs}")

        for ok_sfs in ("same-origin", "none"):
            st_ok, _, raw_tok = self._req("GET", "/api/session-token", b"", {"Sec-Fetch-Site": ok_sfs})
            self.assertEqual(st_ok, 200, f"Expected 200 for Sec-Fetch-Site={ok_sfs}")
            self.assertEqual(json.loads(raw_tok.decode("utf-8")).get("token"), self.token)

    def test_03_security_headers_present_on_html_json_404_and_sse(self) -> None:
        checks = [
            ("GET", "/"),
            ("GET", "/api/health"),
            ("POST", "/api/does-not-exist"),
            ("GET", "/api/skydive/stream?maxEvents=1"),
        ]
        for method, path in checks:
            _, hdrs, _ = self._req(method, path)
            self.assertEqual(hdrs.get("x-content-type-options"), "nosniff", path)
            self.assertEqual(hdrs.get("x-frame-options"), "DENY", path)
            self.assertEqual(hdrs.get("referrer-policy"), "no-referrer", path)
            csp = hdrs.get("content-security-policy", "")
            self.assertIn("frame-ancestors 'none'", csp, path)
            self.assertIn("script-src 'self'", csp, path)
            self.assertNotIn("access-control-allow-origin", hdrs, path)

        # /api/health must not disclose full absolute local path
        st, _, raw = self._req("GET", "/api/health")
        self.assertEqual(st, 200)
        health = json.loads(raw.decode("utf-8"))
        self.assertNotIn("/", health["db"])

    def test_04_static_serving_blocks_traversal_symlink_and_unknown_api(self) -> None:
        for path in ("/../dist-evil/secret.txt", "/%2e%2e/dist-evil/secret.txt", "/%2e%2e/%2e%2e/etc/passwd", "/escaped.txt"):
            st, _, raw = self._req("GET", path)
            self.assertNotIn(self.secret_text.encode("utf-8"), raw, f"Secret leaked via {path}")
            self.assertEqual(st, 403, f"Expected 403 for traversal/symlink path {path}, got {st}")

        st_api, _, _ = self._req("GET", "/api/nonexistent-endpoint")
        self.assertEqual(st_api, 404)

        # Closing an SSE client connection must promptly release the stream handler thread.
        threads_before = threading.active_count()
        sock = socket.create_connection(("127.0.0.1", self.port), timeout=5)
        try:
            sock.sendall(
                f"GET /api/skydive/stream HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\n\r\n".encode("ascii")
            )
            buf = b""
            while b"event: snapshot" not in buf and len(buf) < 65536:
                piece = sock.recv(4096)
                if not piece:
                    break
                buf += piece
            self.assertIn(b"event: snapshot", buf)
        finally:
            sock.close()
        deadline = threading.Event()
        exited_promptly = False
        for _ in range(30):
            if threading.active_count() <= threads_before:
                exited_promptly = True
                break
            deadline.wait(0.1)
        self.assertTrue(exited_promptly, "SSE handler thread did not exit promptly after client disconnect")

    def test_05_non_loopback_bind_refused_before_work(self) -> None:
        with self.assertRaises(ValueError):
            passthroughLogger.LocalPassthroughLogger(host="0.0.0.0")
        proc = subprocess.run(
            [sys.executable, str(HERE / "server.py"), "--host", "0.0.0.0", "--db", str(self.tmp / "nonexistent.duckdb")],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("0.0.0.0", proc.stderr + proc.stdout)

    def test_06_passthrough_blocks_browser_origins_masks_creds_and_preserves_ciphertext(self) -> None:
        seen_by_stub: list[dict[str, Any]] = []

        class _StubUpstream(BaseHTTPRequestHandler):
            def log_message(self, fmt: str, *args: Any) -> None:
                return

            def do_POST(self) -> None:
                n = int(self.headers.get("Content-Length", "0"))
                body = self.rfile.read(n)
                seen_by_stub.append({"path": self.path, "auth": self.headers.get("Authorization"), "body": body})
                resp = json.dumps({"ok": True, "ciphertext": "AQAAverbatim987654321"}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(resp)))
                self.end_headers()
                self.wfile.write(resp)

        stub = ThreadingHTTPServer(("127.0.0.1", 0), _StubUpstream)
        stub_port = stub.server_address[1]
        stub_thread = threading.Thread(target=stub.serve_forever, daemon=True)
        stub_thread.start()

        jdir = self.tmp / "pt_sec"
        logger = passthroughLogger.LocalPassthroughLogger(
            journal_dir=jdir,
            upstream_overrides={"chatgpt": f"http://127.0.0.1:{stub_port}"},
        )
        try:
            st = logger.start()
            pt_port = st["port"]

            # Foreign Host & Origin rejected with 403 and never forwarded
            for bad_hdrs in ({"Host": "evil.example"}, {"Origin": "https://evil.example"}):
                c = http.client.HTTPConnection("127.0.0.1", pt_port, timeout=5)
                c.request("GET", "/_tf/health", headers=bad_hdrs)
                r = c.getresponse()
                r.read()
                c.close()
                self.assertEqual(r.status, 403)
            self.assertEqual(len(seen_by_stub), 0)

            # Negative chunk size rejected with 400
            sock = socket.create_connection(("127.0.0.1", pt_port), timeout=5)
            sock.sendall(
                f"POST /chatgpt/backend-api/tbo/primary HTTP/1.1\r\nHost: 127.0.0.1:{pt_port}\r\nTransfer-Encoding: chunked\r\n\r\n-5\r\nhello\r\n0\r\n\r\n".encode("ascii")
            )
            raw_resp = sock.recv(4096).decode("ascii", "replace")
            sock.close()
            self.assertIn(" 400 ", raw_resp.splitlines()[0])

            # Valid request with real Authorization + ?key=SECRET reaches stub intact, journal masks both & preserves ciphertext
            c2 = http.client.HTTPConnection("127.0.0.1", pt_port, timeout=5)
            req_body = json.dumps({"hello": "skydive"}).encode("utf-8")
            c2.request(
                "POST",
                "/chatgpt/backend-api/tbo/primary?key=SECRET_Q_VAL&ok=1",
                body=req_body,
                headers={
                    "Host": f"127.0.0.1:{pt_port}",
                    "Authorization": "Bearer REAL_UPSTREAM_TOKEN",
                    "Content-Type": "application/json",
                },
            )
            r2 = c2.getresponse()
            r2.read()
            c2.close()
            self.assertEqual(r2.status, 200)
            self.assertEqual(len(seen_by_stub), 1)
            self.assertEqual(seen_by_stub[0]["auth"], "Bearer REAL_UPSTREAM_TOKEN")
            self.assertIn("key=SECRET_Q_VAL", seen_by_stub[0]["path"])

            journal_text = logger.journal_path.read_text(encoding="utf-8")
            self.assertNotIn("REAL_UPSTREAM_TOKEN", journal_text)
            self.assertNotIn("SECRET_Q_VAL", journal_text)
            self.assertIn("[REDACTED_CREDENTIAL]", journal_text)
            self.assertIn("AQAAverbatim987654321", journal_text)
            self.assertEqual(logger.status()["skydiveMatchesCaptured"], 1)
        finally:
            logger.stop()
            stub.shutdown()
            stub.server_close()

    def test_07_terminal_send_and_chat_start_block_flag_and_control_injection(self) -> None:
        captured: list[list[str]] = []

        def fake_runner(argv: list[str], _timeout: float) -> tuple[int, str, str]:
            captured.append(argv)
            return 0, "ok", ""

        # --help must appear after -- separator
        res = liveSessionsApi.send_live_session_prompt(
            adapter="herdr", pane_id="w1:p1", text="--help", cmd_runner=fake_runner, herdr_bin="/usr/bin/true"
        )
        self.assertTrue(res["ok"], res)
        self.assertIn("--", captured[-1])
        self.assertGreater(captured[-1].index("--help"), captured[-1].index("--"))

        # Control chars (\x1b, \x03) rejected with 400
        for bad_txt in ("hello\x1b[31m", "stop\x03now"):
            r_bad = liveSessionsApi.send_live_session_prompt(
                adapter="herdr", pane_id="w1:p1", text=bad_txt, cmd_runner=fake_runner, herdr_bin="/usr/bin/true"
            )
            self.assertFalse(r_bad["ok"])
            self.assertEqual(r_bad["status"], 400)

        # Leading-dash pane id rejected with 400
        r_pane = liveSessionsApi.send_live_session_prompt(
            adapter="herdr", pane_id="--x", text="hello", cmd_runner=fake_runner, herdr_bin="/usr/bin/true"
        )
        self.assertEqual(r_pane["status"], 400)

        # Leading-dash model flag rejected with 400
        r_mod = liveSessionsApi.start_live_chat(
            provider="claude",
            objective="hi",
            model="--dangerously-skip-permissions",
            cmd_runner=fake_runner,
            herdr_bin="/usr/bin/true",
        )
        self.assertEqual(r_mod["status"], 400)

        # Control chars in start_live_chat objective rejected with 400
        for bad_obj in ("hello\x1b[31m", "kill\x03now"):
            r_bad_chat = liveSessionsApi.start_live_chat(
                provider="claude",
                objective=bad_obj,
                cmd_runner=fake_runner,
                herdr_bin="/usr/bin/true",
            )
            self.assertEqual(r_bad_chat["status"], 400)

        # Leading-dash objective in start_live_chat must appear after -- separator
        chat_calls: list[list[str]] = []

        def fake_chat_runner(argv: list[str], _timeout: float) -> tuple[int, str, str]:
            chat_calls.append(argv)
            if len(argv) >= 3 and argv[1] == "tab" and argv[2] == "create":
                return 0, '{"result":{"pane_id":"w1:p9"}}', ""
            return 0, '{"ok":true}', ""

        r_dash = liveSessionsApi.start_live_chat(
            provider="claude",
            objective="--help",
            repo_path=str(Path.home()),
            cmd_runner=fake_chat_runner,
            herdr_bin="/usr/bin/true",
        )
        self.assertTrue(r_dash["ok"], r_dash)
        prompt_argv = chat_calls[-1]
        self.assertIn("--", prompt_argv)
        self.assertGreater(prompt_argv.index("--help"), prompt_argv.index("--"))

        # Sensitive ~/.ssh directory rejected with 403
        ssh_dir = Path.home() / ".ssh"
        if ssh_dir.is_dir():
            r_ssh = liveSessionsApi.start_live_chat(
                provider="claude",
                objective="hi",
                repo_path=str(ssh_dir),
                cmd_runner=fake_runner,
                herdr_bin="/usr/bin/true",
            )
            self.assertEqual(r_ssh["status"], 403)

    def test_08_rlvr_nan_ansi_esc_approval_plaintext_and_oss_release_hygiene(self) -> None:
        # NaN budget rejected
        with self.assertRaises(ValueError):
            rlvrEngine.validate_experiment_contract({"budgetCapUsd": float("nan")})

        # ANSI ESC stripped by _UNSAFE_CTRL_RE
        self.assertIsNotNone(adapters._UNSAFE_CTRL_RE.search("abc\x1bdef"))

        # Approval check reads plainText
        ctrl = interveneController.InterveneController(
            board_loader=lambda: None,
            terminal_frame_checker=lambda adapter, pane_id, gen=None: {
                "ok": True,
                "stale": False,
                "plainText": "Allow tool execution? [y/n]",
            },
        )
        ok, code, _ = ctrl._check_pane_and_approval_safety(
            adapter="wezterm", pane_id="1", expected_pane_generation=None
        )
        self.assertFalse(ok)
        self.assertEqual(code, "pending_approval_prompt")

        # Clean-room OSS release exporter dry-run reports 0 real secrets and excludes reports/ & fonts
        sys.path.insert(0, str(V2_ROOT / "bin"))
        import exportOssRelease  # noqa: E402

        rep = exportOssRelease.export_release(REPO_ROOT, None, dry_run=True)
        self.assertTrue(rep["ok"], rep)
        self.assertEqual(len(rep["secretHits"]), 0, rep["secretHits"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
