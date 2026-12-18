"""Unit and integration tests for Tier 1 LocalPassthroughLogger (127.0.0.1)."""

from __future__ import annotations

import hashlib
import http.client
import json
import os
import socket
import stat
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

V2_DIR = Path(__file__).resolve().parent.parent
if str(V2_DIR) not in sys.path:
    sys.path.insert(0, str(V2_DIR))

from capture.passthroughLogger import (  # noqa: E402
    REDACTED_CREDENTIAL_MARKER,
    LocalPassthroughLogger,
)


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class _MockUpstreamState:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.received_requests: list[dict[str, Any]] = []
        self.disconnect_gate = threading.Event()
        self.stall_release = threading.Event()


class _MockUpstreamServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, state: _MockUpstreamState) -> None:
        self.mock_state = state
        super().__init__(("127.0.0.1", 0), _MockUpstreamHandler)

    def handle_error(self, request: Any, client_address: Any) -> None:
        _, exc_val, _ = sys.exc_info()
        if isinstance(exc_val, (BrokenPipeError, ConnectionResetError, ConnectionAbortedError)):
            return
        super().handle_error(request, client_address)


class _MockUpstreamHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:
        return

    def _record_request(self) -> bytes:
        cl = int(self.headers.get("Content-Length") or "0")
        body = self.rfile.read(cl) if cl > 0 else b""
        st: _MockUpstreamState = self.server.mock_state  # type: ignore[attr-defined]
        with st.lock:
            st.received_requests.append(
                {
                    "method": self.command,
                    "path": self.path,
                    "headers": {k.lower(): v for k, v in self.headers.items()},
                    "body": body.decode("utf-8", errors="replace"),
                }
            )
        return body

    def _send_sse_chunk(self, text: str) -> None:
        raw = text.encode("utf-8")
        self.wfile.write(f"{len(raw):x}\r\n".encode("ascii"))
        self.wfile.write(raw)
        self.wfile.write(b"\r\n")
        self.wfile.flush()

    def _finish_sse(self) -> None:
        self.wfile.write(b"0\r\n\r\n")
        self.wfile.flush()

    def do_GET(self) -> None:
        self._record_request()
        if self.path == "/v1/no-content":
            self.send_response(204, "No Content")
            self.send_header("X-Test-Status", "204")
            self.end_headers()
            return
        if self.path == "/v1/not-modified":
            self.send_response(304, "Not Modified")
            self.send_header("ETag", '"etag-v1"')
            self.end_headers()
            return
        raw = b'{"ok":true}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_POST(self) -> None:
        self._record_request()
        st: _MockUpstreamState = self.server.mock_state  # type: ignore[attr-defined]

        if self.path == "/v1/echo":
            raw = json.dumps({"ok": True}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
            return

        if self.path == "/v1/sse-brotli":
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Encoding", "br")
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            for part in (b"\x01\x02\x03brotli-wire-part-1-" * 4, b"\x04\x05\x06brotli-wire-part-2-" * 4):
                self.wfile.write(f"{len(part):x}\r\n".encode("ascii"))
                self.wfile.write(part)
                self.wfile.write(b"\r\n")
                self.wfile.flush()
            self._finish_sse()
            return

        if self.path.startswith("/v1/messages") and not self.path.startswith("/v1/messages-"):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()

            frames = [
                'event: message_start\ndata: {"type":"message_start","message":{"id":"msg_test_01","model":"claude-opus-5-5","usage":{"input_tokens":120,"cache_read_input_tokens":45}}}\n\n',
                'event: content_block_start\ndata: {"type":"content_block_start","index":0,"content_block":{"type":"thinking","thinking":""}}\n\n',
                'event: content_block_delta\ndata: {"type":"content_block_delta","index":0,"delta":{"type":"thinking_delta","thinking":"Step 1: Verify Ω ≈ π "}}\n\n',
                'event: content_block_delta\ndata: {"type":"content_block_delta","index":0,"delta":{"type":"thinking_delta","thinking":"before committing."}}\n\n',
                'event: content_block_delta\ndata: {"type":"content_block_delta","index":0,"delta":{"type":"signature_delta","signature":"EqoBCkYIAxgCIkB_PartOne_"}}\n\n',
                'event: content_block_delta\ndata: {"type":"content_block_delta","index":0,"delta":{"type":"signature_delta","signature":"PartTwo_9988776655=="}}\n\n',
                'event: content_block_stop\ndata: {"type":"content_block_stop","index":0}\n\n',
                'event: content_block_start\ndata: {"type":"content_block_start","index":1,"content_block":{"type":"redacted_thinking","data":"Cm0KRedactedOpaqueBlobVerbatim987654321=="}}\n\n',
                'event: content_block_delta\ndata: {"type":"content_block_delta","index":2,"delta":{"type":"text_delta","text":"All checks green."}}\n\n',
                'event: message_delta\ndata: {"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":34}}\n\n',
                'event: message_stop\ndata: {"type":"message_stop"}\n\n',
            ]
            for frame in frames:
                self._send_sse_chunk(frame)
            self._finish_sse()
            return

        if self.path == "/v1/responses":
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()

            raw_enc = "gAAAAABnOpenAIVerbatim_" + ("0123456789abcdef" * 20) + "=="
            frames = [
                'event: response.reasoning_summary_text.delta\ndata: {"type":"response.reasoning_summary_text.delta","delta":"Auditing lock path "}\n\n',
                'event: response.reasoning_summary_text.delta\ndata: {"type":"response.reasoning_summary_text.delta","delta":"and verifying digest."}\n\n',
                f'event: response.output_item.done\ndata: {json.dumps({"type": "response.output_item.done", "item": {"id": "rs_01", "type": "reasoning", "summary": [{"type": "summary_text", "text": "Auditing lock path and verifying digest."}], "encrypted_content": raw_enc}})}\n\n',
                'event: response.output_text.delta\ndata: {"type":"response.output_text.delta","delta":"Verified."}\n\n',
                f'event: response.completed\ndata: {json.dumps({"type": "response.completed", "response": {"id": "resp_01", "usage": {"input_tokens": 210, "output_tokens": 55, "reasoning_output_tokens": 19}}})}\n\n',
            ]
            for frame in frames:
                self._send_sse_chunk(frame)
            self._finish_sse()
            return

        if self.path == "/backend-api/codex/responses":
            # Matches ChatGPT Codex backend behavior: HTTP 200 chunked SSE stream with NO Content-Type header.
            self.send_response(200)
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()

            raw_enc = "gAAAAABnChatGPTCodexVerbatim_" + ("abcdef0123456789" * 16) + "=="
            frames = [
                'event: response.reasoning_summary_text.delta\ndata: {"type":"response.reasoning_summary_text.delta","delta":"**Checking prime** "}\n\n',
                f'event: response.output_item.done\ndata: {json.dumps({"type": "response.output_item.done", "item": {"id": "rs_cg_01", "type": "reasoning", "summary": [{"type": "summary_text", "text": "**Checking prime**"}], "encrypted_content": raw_enc}})}\n\n',
                'event: response.output_text.delta\ndata: {"type":"response.output_text.delta","delta":"101"}\n\n',
                f'event: response.completed\ndata: {json.dumps({"type": "response.completed", "response": {"id": "resp_cg_01", "usage": {"input_tokens": 90, "output_tokens": 12}}})}\n\n',
            ]
            for frame in frames:
                self._send_sse_chunk(frame)
            self._finish_sse()
            return

        if self.path == "/v1/messages-disconnect":
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            try:
                self._send_sse_chunk(
                    'event: content_block_delta\ndata: {"type":"content_block_delta","index":0,"delta":{"type":"thinking_delta","thinking":"Partial trace chunk 1. "}}\n\n'
                )
                self._send_sse_chunk(
                    'event: content_block_delta\ndata: {"type":"content_block_delta","index":0,"delta":{"type":"thinking_delta","thinking":"Partial trace chunk 2."}}\n\n'
                )
                # Wait for client to close socket mid-stream, then push more chunks to trigger write failure.
                st.disconnect_gate.wait(timeout=5.0)
                for i in range(6):
                    self._send_sse_chunk(
                        f'event: content_block_delta\ndata: {{"type":"content_block_delta","index":0,"delta":{{"type":"thinking_delta","thinking":"Late chunk {i} "}}}}\n\n'
                    )
                    time.sleep(0.03)
                self._finish_sse()
            except OSError:
                return
            return

        if self.path == "/v1/messages-timeout":
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            try:
                self._send_sse_chunk(
                    'event: content_block_delta\ndata: {"type":"content_block_delta","index":0,"delta":{"type":"thinking_delta","thinking":"Before timeout delta A. "}}\n\n'
                )
                self._send_sse_chunk(
                    'event: content_block_delta\ndata: {"type":"content_block_delta","index":0,"delta":{"type":"thinking_delta","thinking":"Before timeout delta B."}}\n\n'
                )
                st.stall_release.wait(timeout=3.0)
            except OSError:
                return
            return

        if self.path == "/v1/chat/completions":
            payload = {
                "id": "chatcmpl_local_1",
                "model": "qwen3-coder-local",
                "choices": [
                    {
                        "index": 0,
                        "message": {
                            "role": "assistant",
                            "reasoning_content": "Local MLX full reasoning trace.",
                            "content": "Ready.",
                        },
                    }
                ],
                "usage": {"prompt_tokens": 40, "completion_tokens": 18, "total_tokens": 58},
            }
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
            self.wfile.flush()
            return

        raw = b'{"error":"not_found"}'
        self.send_response(404)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


class LocalPassthroughLoggerTest(unittest.TestCase):
    def setUp(self) -> None:
        self.mock_state = _MockUpstreamState()
        self.mock_server = _MockUpstreamServer(self.mock_state)
        self.mock_port = int(self.mock_server.server_address[1])
        self.mock_thread = threading.Thread(
            target=self.mock_server.serve_forever,
            kwargs={"poll_interval": 0.05},
            daemon=True,
        )
        self.mock_thread.start()
        self.mock_base = f"http://127.0.0.1:{self.mock_port}"

    def tearDown(self) -> None:
        self.mock_state.disconnect_gate.set()
        self.mock_state.stall_release.set()
        self.mock_server.shutdown()
        self.mock_server.server_close()
        self.mock_thread.join(timeout=3.0)

    def _http_request(
        self,
        port: int,
        method: str,
        path: str,
        body: bytes | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, str], bytes]:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10.0)
        try:
            conn.request(method, path, body=body, headers=headers or {})
            resp = conn.getresponse()
            data = resp.read()
            hdrs = {k.lower(): v for k, v in resp.getheaders()}
            return resp.status, hdrs, data
        finally:
            conn.close()

    def test_rejects_non_loopback_hosts_and_keeps_tls_verification_intact(self) -> None:
        for bad_host in ("0.0.0.0", "::", "localhost", "192.168.1.50", "example.com"):
            with self.assertRaises(ValueError):
                LocalPassthroughLogger(host=bad_host, port=0)

        src = (V2_DIR / "capture" / "passthroughLogger.py").read_text(encoding="utf-8")
        self.assertIn("ssl.create_default_context()", src)
        self.assertNotIn("CERT_NONE", src)
        self.assertNotIn("check_hostname = False", src)

    def test_anthropic_and_openai_sse_capture_credential_masking_and_opaque_parity(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            jdir = Path(tmp) / "journal"
            logger = LocalPassthroughLogger(
                host="127.0.0.1",
                port=0,
                journal_dir=jdir,
                upstream_overrides={"anthropic": self.mock_base, "openai": self.mock_base},
                custom_upstreams={"mlxServe": self.mock_base},
            )
            st = logger.start()
            try:
                self.assertTrue(st["ok"])
                self.assertTrue(st["running"])
                self.assertEqual(st["host"], "127.0.0.1")
                self.assertGreater(st["port"], 0)
                self.assertEqual(st["anthropicBaseUrl"], f"http://127.0.0.1:{st['port']}/anthropic")
                self.assertEqual(st["openaiBaseUrl"], f"http://127.0.0.1:{st['port']}/openai/v1")
                self.assertTrue(st["tlsVerificationIntact"])

                # Health endpoint check
                code, _, raw_h = self._http_request(st["port"], "GET", "/_tf/health")
                self.assertEqual(code, 200)
                health_doc = json.loads(raw_h.decode("utf-8"))
                self.assertEqual(health_doc["journalPath"], str(logger.journal_path))

                # 1. Anthropic SSE request with real secrets + system prompt + tool schemas
                anth_req_body = json.dumps(
                    {
                        "model": "claude-opus-5-5",
                        "stream": True,
                        "system": "Inspect every reasoning trace without truncation.",
                        "tools": [{"name": "read_file", "input_schema": {"type": "object"}}],
                        "messages": [{"role": "user", "content": "Verify pipeline."}],
                    }
                ).encode("utf-8")
                anth_secret = "sk-ant-live-secret-99887766"
                cookie_secret = "session=secret_cookie_value_123"
                code, _, raw_anth = self._http_request(
                    st["port"],
                    "POST",
                    "/anthropic/v1/messages?beta=true&tf_launch_id=launch_anth_01",
                    body=anth_req_body,
                    headers={
                        "Content-Type": "application/json",
                        "x-api-key": anth_secret,
                        "Cookie": cookie_secret,
                        "X-TF-Run-Id": "run_anth_01",
                    },
                )
                self.assertEqual(code, 200)
                self.assertIn(b"All checks green.", raw_anth)

                # 2. OpenAI SSE request with Authorization bearer token
                oai_secret = "Bearer sk-openai-live-secret-55443322"
                oai_req_body = json.dumps(
                    {
                        "model": "gpt-6.3-astra",
                        "stream": True,
                        "input": "Check encrypted reasoning preservation.",
                    }
                ).encode("utf-8")
                code, _, raw_oai = self._http_request(
                    st["port"],
                    "POST",
                    "/openai/v1/responses",
                    body=oai_req_body,
                    headers={
                        "Content-Type": "application/json",
                        "Authorization": oai_secret,
                        "X-TF-Run-Id": "run_oai_01",
                    },
                )
                self.assertEqual(code, 200)
                self.assertIn(b"Verified.", raw_oai)

                # 3. Custom local MLX upstream route + unknown custom 404
                code, _, raw_mlx = self._http_request(
                    st["port"],
                    "POST",
                    "/custom/mlxServe/v1/chat/completions",
                    body=json.dumps({"model": "qwen3-coder-local", "messages": []}).encode("utf-8"),
                    headers={"Content-Type": "application/json", "X-TF-Run-Id": "run_mlx_01"},
                )
                self.assertEqual(code, 200)
                self.assertIn(b"Local MLX full reasoning trace.", raw_mlx)

                code_404, _, _ = self._http_request(st["port"], "GET", "/custom/unknown/v1/models")
                self.assertEqual(code_404, 404)

                # Verify real upstream received unmasked credentials and preserved query params cleanly
                with self.mock_state.lock:
                    reqs = list(self.mock_state.received_requests)
                self.assertEqual(reqs[0]["path"], "/v1/messages?beta=true")
                self.assertEqual(reqs[0]["headers"].get("x-api-key"), anth_secret)
                self.assertEqual(reqs[0]["headers"].get("cookie"), cookie_secret)
                self.assertEqual(reqs[1]["headers"].get("authorization"), oai_secret)

                # Verify ZERO raw secret leakage anywhere in the persisted JSONL journal
                journal_raw = logger.journal_path.read_text(encoding="utf-8")
                self.assertNotIn(anth_secret, journal_raw)
                self.assertNotIn(cookie_secret, journal_raw)
                self.assertNotIn(oai_secret, journal_raw)
                self.assertIn(REDACTED_CREDENTIAL_MARKER, journal_raw)

                # Verify Anthropic events via events_since(run_id="run_anth_01")
                anth_events = logger.events_since(0, run_id="run_anth_01")
                anth_kinds = [e["kind"] for e in anth_events]
                self.assertIn("request", anth_kinds)
                self.assertIn("thinking_delta", anth_kinds)
                self.assertIn("opaque_blob", anth_kinds)
                self.assertIn("usage", anth_kinds)
                self.assertIn("response_done", anth_kinds)

                # Monotonic seq & accurate byte_offset on disk
                all_events = logger.events_since(0)
                seqs = [e["seq"] for e in all_events]
                self.assertEqual(seqs, list(range(1, len(all_events) + 1)))
                raw_bytes = logger.journal_path.read_bytes()
                for ev in all_events:
                    off = ev["byte_offset"]
                    end_nl = raw_bytes.index(b"\n", off)
                    disk_rec = json.loads(raw_bytes[off:end_nl].decode("utf-8"))
                    self.assertEqual(disk_rec["seq"], ev["seq"])
                    self.assertEqual(disk_rec["sha256"], ev["sha256"])

                # Full request body preserved verbatim (system prompt + tools)
                anth_req_ev = next(e for e in anth_events if e["kind"] == "request")
                self.assertEqual(
                    anth_req_ev["payload"]["body_json"]["system"],
                    "Inspect every reasoning trace without truncation.",
                )
                self.assertEqual(anth_req_ev["payload"]["body_json"]["tools"][0]["name"], "read_file")
                self.assertEqual(anth_req_ev["payload"]["headers"]["x-api-key"], REDACTED_CREDENTIAL_MARKER)

                # Reassembled thinking_delta matches verbatim UTF-8
                anth_thinking = "".join(e.get("text", "") for e in anth_events if e["kind"] == "thinking_delta")
                self.assertEqual(anth_thinking, "Step 1: Verify Ω ≈ π before committing.")

                # Verbatim opaque blobs: assembled signature + redacted_thinking.data
                anth_blobs = [b for e in anth_events for b in (e.get("opaque_blobs") or [])]
                expected_sig = "EqoBCkYIAxgCIkB_PartOne_PartTwo_9988776655=="
                expected_redacted = "Cm0KRedactedOpaqueBlobVerbatim987654321=="
                sig_blob = next((b for b in anth_blobs if b.get("assembled") and b["field"] == "signature"), None)
                self.assertIsNotNone(sig_blob)
                assert sig_blob is not None
                self.assertEqual(sig_blob["value"], expected_sig)
                self.assertEqual(sig_blob["sha256"], _sha256_text(expected_sig))

                red_blob = next((b for b in anth_blobs if b["field"] == "data"), None)
                self.assertIsNotNone(red_blob)
                assert red_blob is not None
                self.assertEqual(red_blob["value"], expected_redacted)
                self.assertEqual(red_blob["sha256"], _sha256_text(expected_redacted))

                # OpenAI reasoning_summary_text.delta + verbatim encrypted_content byte parity
                oai_events = logger.events_since(0, run_id="run_oai_01")
                oai_thinking = "".join(e.get("text", "") for e in oai_events if e["kind"] == "thinking_delta")
                self.assertEqual(oai_thinking, "Auditing lock path and verifying digest.")

                expected_enc = "gAAAAABnOpenAIVerbatim_" + ("0123456789abcdef" * 20) + "=="
                oai_blobs = [b for e in oai_events for b in (e.get("opaque_blobs") or [])]
                enc_blob = next((b for b in oai_blobs if b["field"] == "encrypted_content"), None)
                self.assertIsNotNone(enc_blob)
                assert enc_blob is not None
                self.assertEqual(enc_blob["value"], expected_enc)
                self.assertEqual(enc_blob["sha256"], _sha256_text(expected_enc))

                # Check /_tf/stats counters
                code, _, raw_stats = self._http_request(st["port"], "GET", "/_tf/stats")
                self.assertEqual(code, 200)
                stats_doc = json.loads(raw_stats.decode("utf-8"))
                self.assertEqual(stats_doc["requestsCaptured"], 3)
                self.assertGreaterEqual(stats_doc["sseEventsCaptured"], 14)
                self.assertGreaterEqual(stats_doc["opaqueBlobsPreserved"], 5)
                self.assertGreater(stats_doc["bytesCaptured"], 500)

                # Seal journal: verify SHA-256 manifest + chmod 0400 owner-only read-only protection
                manifest = logger.seal_journal()
                self.assertTrue(manifest["ok"])
                self.assertEqual(manifest["fileMode"], "0400")
                self.assertEqual(
                    manifest["journalSha256"],
                    hashlib.sha256(logger.journal_path.read_bytes()).hexdigest(),
                )
                self.assertEqual(stat.S_IMODE(logger.journal_path.stat().st_mode), 0o400)
                mpath = Path(manifest["manifestPath"])
                self.assertEqual(stat.S_IMODE(mpath.stat().st_mode), 0o400)
                with self.assertRaises(RuntimeError):
                    logger._append_event(provider="openai", kind="sse_delta", payload={"after_seal": True})
                # Restore write bits briefly inside tmpdir cleanup safety on macOS/POSIX
                os.chmod(logger.journal_path, 0o600)
                os.chmod(mpath, 0o600)
            finally:
                logger.stop()

    def test_midstream_client_disconnect_preserves_partial_thinking_traces(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            logger = LocalPassthroughLogger(
                host="127.0.0.1",
                port=0,
                journal_dir=Path(tmp),
                upstream_overrides={"anthropic": self.mock_base},
            )
            st = logger.start()
            try:
                # Open raw TCP socket, send request, read first 2 thinking_delta chunks, then brutally close.
                sock = socket.create_connection(("127.0.0.1", st["port"]), timeout=5.0)
                req_raw = (
                    "POST /anthropic/v1/messages-disconnect HTTP/1.1\r\n"
                    f"Host: 127.0.0.1:{st['port']}\r\n"
                    "Content-Type: application/json\r\n"
                    "X-TF-Run-Id: run_disconnect_01\r\n"
                    "Content-Length: 2\r\n"
                    "\r\n"
                    "{}"
                ).encode("utf-8")
                sock.sendall(req_raw)

                received = b""
                deadline = time.monotonic() + 5.0
                while b"Partial trace chunk 2." not in received and time.monotonic() < deadline:
                    piece = sock.recv(4096)
                    if not piece:
                        break
                    received += piece
                self.assertIn(b"Partial trace chunk 1.", received)
                self.assertIn(b"Partial trace chunk 2.", received)

                # Disconnect abruptly before upstream finishes, then release upstream writes.
                sock.close()
                self.mock_state.disconnect_gate.set()

                # Wait briefly for proxy handler to detect BrokenPipe/ConnectionReset and flush stream_interrupted.
                deadline = time.monotonic() + 5.0
                interrupted = []
                while time.monotonic() < deadline:
                    evs = logger.events_since(0, run_id="run_disconnect_01")
                    interrupted = [e for e in evs if e["kind"] == "stream_interrupted"]
                    if interrupted:
                        break
                    time.sleep(0.05)

                evs = logger.events_since(0, run_id="run_disconnect_01")
                thinking_txt = "".join(e.get("text", "") for e in evs if e["kind"] == "thinking_delta")
                self.assertIn("Partial trace chunk 1. Partial trace chunk 2.", thinking_txt)
                self.assertTrue(interrupted, f"Expected stream_interrupted event, got kinds={[e['kind'] for e in evs]}")
            finally:
                logger.stop()

    def test_upstream_timeout_preserves_partial_thinking_traces(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            logger = LocalPassthroughLogger(
                host="127.0.0.1",
                port=0,
                journal_dir=Path(tmp),
                upstream_overrides={"anthropic": self.mock_base},
                request_timeout=0.35,
            )
            st = logger.start()
            try:
                conn = http.client.HTTPConnection("127.0.0.1", st["port"], timeout=5.0)
                try:
                    conn.request(
                        "POST",
                        "/anthropic/v1/messages-timeout",
                        body=b"{}",
                        headers={"Content-Type": "application/json", "X-TF-Run-Id": "run_timeout_01"},
                    )
                    resp = conn.getresponse()
                    try:
                        resp.read()
                    except (http.client.IncompleteRead, OSError):
                        pass
                finally:
                    conn.close()

                # Wait briefly for timeout stream_interrupted event to flush
                deadline = time.monotonic() + 3.0
                interrupted = []
                while time.monotonic() < deadline:
                    evs = logger.events_since(0, run_id="run_timeout_01")
                    interrupted = [e for e in evs if e["kind"] == "stream_interrupted"]
                    if interrupted:
                        break
                    time.sleep(0.05)

                evs = logger.events_since(0, run_id="run_timeout_01")
                thinking_txt = "".join(e.get("text", "") for e in evs if e["kind"] == "thinking_delta")
                self.assertEqual(thinking_txt, "Before timeout delta A. Before timeout delta B.")
                self.assertEqual(len(interrupted), 1)
                self.assertIn("Timeout", interrupted[0]["payload"]["reason"])
            finally:
                logger.stop()

    def test_https_proxy_tunnel_keeps_tls_verification_intact(self) -> None:
        from unittest import mock

        captured_calls: list[tuple[str, tuple, dict]] = []

        class FakeHTTPSConn:
            def __init__(self, host: str, port: int = 443, timeout: float = 30.0, context=None):
                captured_calls.append(("init", (host, port), {"has_ctx": context is not None, "verify": getattr(context, "verify_mode", None), "check_hostname": getattr(context, "check_hostname", None)}))
                self.tunnel = None

            def set_tunnel(self, host: str, port: int | None = None) -> None:
                self.tunnel = (host, port)
                captured_calls.append(("tunnel", (host, port), {}))

            def request(self, *args, **kwargs) -> None:
                raise OSError("stop-after-connect")

            def close(self) -> None:
                return

        with tempfile.TemporaryDirectory() as tmp:
            logger = LocalPassthroughLogger(
                host="127.0.0.1",
                port=0,
                journal_dir=Path(tmp),
                upstream_overrides={"openai": "https://api.openai.com"},
            )
            st = logger.start()
            try:
                with (
                    mock.patch("urllib.request.getproxies", return_value={"https": "http://127.0.0.1:9999"}),
                    mock.patch("urllib.request.proxy_bypass", return_value=False),
                    mock.patch("http.client.HTTPSConnection", FakeHTTPSConn),
                ):
                    code, _, _ = self._http_request(st["port"], "GET", "/openai/v1/models")
                    self.assertEqual(code, 502)
            finally:
                logger.stop()

        self.assertEqual(captured_calls[0][0], "init")
        self.assertEqual(captured_calls[0][1], ("127.0.0.1", 9999))
        self.assertTrue(captured_calls[0][2]["has_ctx"])
        self.assertTrue(captured_calls[0][2]["check_hostname"])
        self.assertEqual(captured_calls[1], ("tunnel", ("api.openai.com", 443), {}))

    def test_path_scoped_run_launch_attribution_and_bounded_memory_disk_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            logger = LocalPassthroughLogger(
                host="127.0.0.1",
                port=0,
                journal_dir=Path(tmp),
                upstream_overrides={"openai": self.mock_base, "anthropic": self.mock_base},
            )
            logger._max_in_memory_events = 4
            logger._events = type(logger._events)(maxlen=4)
            st = logger.start()
            try:
                scoped_url = logger.scoped_base_url("run-concurrent-A", "launch-p1")
                self.assertTrue(scoped_url.endswith("/run/run-concurrent-A/launch/launch-p1"))
                code, _, _ = self._http_request(
                    st["port"],
                    "POST",
                    "/run/run-concurrent-A/launch/launch-p1/openai/v1/responses",
                    body=json.dumps({"model": "gpt-6.3-astra", "input": "test"}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                )
                self.assertEqual(code, 200)
                code2, _, _ = self._http_request(
                    st["port"],
                    "POST",
                    "/run/run-concurrent-B/launch/launch-p2/anthropic/v1/messages",
                    body=json.dumps({"model": "claude-fable-5-2", "messages": []}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                )
                self.assertEqual(code2, 200)

                # In-memory ring buffer stays bounded at maxlen=4 while total_events > 4
                self.assertLessEqual(len(logger._events), 4)
                self.assertGreater(logger._total_events, 4)

                # events_since(0) seamlessly falls back to on-disk journal and filters run_id cleanly
                run_a_evs = logger.events_since(0, run_id="run-concurrent-A")
                run_b_evs = logger.events_since(0, run_id="run-concurrent-B")
                self.assertGreaterEqual(len(run_a_evs), 4)
                self.assertGreaterEqual(len(run_b_evs), 4)
                self.assertTrue(all(e["launch_id"] == "launch-p1" for e in run_a_evs))
                self.assertTrue(all(e["launch_id"] == "launch-p2" for e in run_b_evs))

                done_a = [e for e in run_a_evs if e["kind"] == "response_done"][0]
                self.assertEqual(len(done_a["payload"]["raw_wire_sha256"]), 64)
                req_a = [e for e in run_a_evs if e["kind"] == "request"][0]
                self.assertEqual(len(req_a["payload"]["raw_body_sha256"]), 64)
                self.assertNotIn("body_raw", req_a["payload"])
            finally:
                logger.stop()

    def test_chatgpt_codex_sse_without_content_type_parses_thinking_and_opaque_blobs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            logger = LocalPassthroughLogger(
                host="127.0.0.1",
                port=0,
                journal_dir=Path(tmp),
                upstream_overrides={"chatgpt": self.mock_base},
            )
            st = logger.start()
            try:
                code, _, _ = self._http_request(
                    st["port"],
                    "POST",
                    "/run/run-cg/launch/launch-cg/chatgpt/backend-api/codex/responses",
                    body=json.dumps({"model": "gpt-6.3-astra", "stream": True, "input": "test"}).encode("utf-8"),
                    headers={"Content-Type": "application/json", "Accept": "text/event-stream"},
                )
                self.assertEqual(code, 200)
                evs = logger.events_since(0, run_id="run-cg")
                kinds = [e["kind"] for e in evs]
                self.assertIn("thinking_delta", kinds)
                self.assertIn("opaque_blob", kinds)
                self.assertIn("usage", kinds)
                opaque_vals = [
                    b["value"]
                    for e in evs
                    if e["kind"] == "opaque_blob"
                    for b in (e.get("opaque_blobs") or [])
                ]
                self.assertTrue(any(v.startswith("gAAAAABnChatGPTCodexVerbatim_") for v in opaque_vals))
                done = [e for e in evs if e["kind"] == "response_done"][0]
                self.assertEqual(done["payload"]["sse_events_count"], 4)
            finally:
                logger.stop()

    def test_no_body_204_and_304_omit_chunked_and_body_framing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            logger = LocalPassthroughLogger(
                host="127.0.0.1",
                port=0,
                journal_dir=Path(tmp),
                upstream_overrides={"openai": self.mock_base},
            )
            st = logger.start()
            try:
                for path, expected_status in (("/openai/v1/no-content", 204), ("/openai/v1/not-modified", 304)):
                    sock = socket.create_connection(("127.0.0.1", st["port"]), timeout=5.0)
                    try:
                        req = (
                            f"GET {path} HTTP/1.1\r\n"
                            f"Host: 127.0.0.1:{st['port']}\r\n"
                            "Connection: close\r\n"
                            "\r\n"
                        ).encode("ascii")
                        sock.sendall(req)
                        raw = b""
                        while True:
                            part = sock.recv(4096)
                            if not part:
                                break
                            raw += part
                    finally:
                        sock.close()
                    head, _, body = raw.partition(b"\r\n\r\n")
                    head_text = head.decode("ascii", "replace")
                    self.assertIn(f" {expected_status} ", head_text.splitlines()[0])
                    self.assertNotIn("transfer-encoding:", head_text.lower())
                    self.assertEqual(body, b"", f"Status {expected_status} must send zero body bytes, got {body!r}")
            finally:
                logger.stop()

    def test_lf_chunked_request_expect_header_strip_and_extended_secret_masking(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            logger = LocalPassthroughLogger(
                host="127.0.0.1",
                port=0,
                journal_dir=Path(tmp),
                upstream_overrides={"openai": self.mock_base},
            )
            st = logger.start()
            try:
                # 1. Bare LF chunk terminators must not eat the next chunk size line.
                sock = socket.create_connection(("127.0.0.1", st["port"]), timeout=5.0)
                try:
                    raw_req = (
                        "POST /openai/v1/echo HTTP/1.1\r\n"
                        f"Host: 127.0.0.1:{st['port']}\r\n"
                        "Transfer-Encoding: chunked\r\n"
                        "Connection: close\r\n"
                        "\r\n"
                        "5\nhello\n6\n world\n0\n\n"
                    ).encode("ascii")
                    sock.sendall(raw_req)
                    raw_resp = b""
                    while True:
                        part = sock.recv(4096)
                        if not part:
                            break
                        raw_resp += part
                finally:
                    sock.close()
                self.assertIn(b" 200 ", raw_resp.splitlines()[0])

                # 2. Invalid chunk terminator returns 400.
                sock_bad = socket.create_connection(("127.0.0.1", st["port"]), timeout=5.0)
                try:
                    sock_bad.sendall(
                        (
                            "POST /openai/v1/echo HTTP/1.1\r\n"
                            f"Host: 127.0.0.1:{st['port']}\r\n"
                            "Transfer-Encoding: chunked\r\n"
                            "Connection: close\r\n"
                            "\r\n"
                            "3\r\nabcXYZ\r\n0\r\n\r\n"
                        ).encode("ascii")
                    )
                    bad_resp = sock_bad.recv(4096)
                finally:
                    sock_bad.close()
                self.assertIn(b" 400 ", bad_resp.splitlines()[0])

                # 3. Expect: 100-continue is stripped before forwarding upstream; extended API headers are masked in journal.
                ext_secret = "sk-extra-openai-key-778899"
                csrf_secret = "csrf-secret-value-4455"
                code, _, _ = self._http_request(
                    st["port"],
                    "POST",
                    "/openai/v1/echo",
                    body=b'{"ping":1}',
                    headers={
                        "Content-Type": "application/json",
                        "Expect": "100-continue",
                        "X-OpenAI-Api-Key": ext_secret,
                        "X-CSRF-Token": csrf_secret,
                    },
                )
                self.assertEqual(code, 200)
                with self.mock_state.lock:
                    reqs = list(self.mock_state.received_requests)
                self.assertEqual(reqs[0]["body"], "hello world")
                self.assertNotIn("expect", reqs[-1]["headers"])
                self.assertEqual(reqs[-1]["headers"].get("x-openai-api-key"), ext_secret)
                self.assertEqual(reqs[-1]["headers"].get("x-csrf-token"), csrf_secret)

                journal_raw = logger.journal_path.read_text(encoding="utf-8")
                self.assertNotIn(ext_secret, journal_raw)
                self.assertNotIn(csrf_secret, journal_raw)
            finally:
                logger.stop()

    def test_timeout_env_override_and_unsupported_encoding_sse_spill_verbatim(self) -> None:
        from unittest import mock
        import capture.passthroughLogger as pt_mod

        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.dict(os.environ, {"TF_PASSTHROUGH_TIMEOUT_SEC": "720"}):
                logger = LocalPassthroughLogger(
                    host="127.0.0.1",
                    port=0,
                    journal_dir=Path(tmp),
                    upstream_overrides={"openai": self.mock_base},
                )
            self.assertEqual(logger.request_timeout, 720.0)
            self.assertEqual(logger.status()["requestTimeoutSec"], 720.0)

            with mock.patch.dict(os.environ, {"TF_PASSTHROUGH_TIMEOUT_SEC": "5"}):
                clamped = LocalPassthroughLogger(host="127.0.0.1", port=0, journal_dir=Path(tmp))
            self.assertEqual(clamped.request_timeout, 30.0)

            st = logger.start()
            try:
                expected_wire = (b"\x01\x02\x03brotli-wire-part-1-" * 4) + (b"\x04\x05\x06brotli-wire-part-2-" * 4)
                with mock.patch.object(pt_mod, "MAX_INLINE_UNSUPPORTED_WIRE_BYTES", 32):
                    code, hdrs, wire_body = self._http_request(
                        st["port"],
                        "POST",
                        "/openai/v1/sse-brotli",
                        body=b"{}",
                        headers={"Content-Type": "application/json", "X-TF-Run-Id": "run_br_spill"},
                    )
                self.assertEqual(code, 200)
                self.assertEqual(hdrs.get("content-encoding"), "br")
                self.assertEqual(wire_body, expected_wire)

                deadline = time.monotonic() + 2.0
                evs: list[dict[str, Any]] = []
                done_list: list[dict[str, Any]] = []
                while time.monotonic() < deadline:
                    evs = logger.events_since(0, run_id="run_br_spill")
                    done_list = [e for e in evs if e["kind"] == "response_done"]
                    if done_list:
                        break
                    time.sleep(0.02)
                self.assertTrue(done_list, f"Expected response_done event, got {[e['kind'] for e in evs]}")
                done = done_list[0]
                pl = done["payload"]
                self.assertEqual(pl["decode_skipped_encoding"], "br")
                self.assertNotIn("raw_wire_base64", pl)
                spill_path = Path(pl["raw_wire_file"])
                self.assertTrue(spill_path.is_file())
                self.assertEqual(stat.S_IMODE(spill_path.stat().st_mode), 0o600)
                self.assertEqual(spill_path.read_bytes(), expected_wire)
                self.assertEqual(pl["raw_wire_sha256"], hashlib.sha256(expected_wire).hexdigest())
            finally:
                logger.stop()


if __name__ == "__main__":
    unittest.main()
