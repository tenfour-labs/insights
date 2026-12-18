"""Deterministic unit tests for Release 4 local checkpoint replay harness."""

from __future__ import annotations

import hashlib
import http.server
import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
V2_ROOT = HERE.parent
if str(V2_ROOT) not in sys.path:
    sys.path.insert(0, str(V2_ROOT))

from studio import checkpointReplay as cr  # noqa: E402
from studio import studioEngine as se  # noqa: E402


class _MockLocalModelServer:
    def __init__(self, mode: str = "ollama_ok") -> None:
        self.mode = mode
        self.requests: list[dict[str, Any]] = []
        outer = self

        class _Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def do_POST(self) -> None:  # noqa: N802
                n = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(n).decode("utf-8")
                body = json.loads(raw)
                outer.requests.append({"path": self.path, "body": body})

                if outer.mode == "overflow_http":
                    err = json.dumps({"error": "prompt exceeds maximum context length (overflow)"}).encode("utf-8")
                    self.send_response(400)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(err)))
                    self.end_headers()
                    self.wfile.write(err)
                    return

                if outer.mode == "overflow_length":
                    resp = {
                        "model": body.get("model"),
                        "done": True,
                        "done_reason": "length",
                        "message": {"role": "assistant", "content": "partial"},
                    }
                elif self.path.endswith("/api/chat"):
                    resp = {
                        "model": body.get("model"),
                        "done": True,
                        "done_reason": "stop",
                        "prompt_eval_count": 42,
                        "eval_count": 18,
                        "message": {
                            "role": "assistant",
                            "thinking": "Full unredacted local reasoning trace step 1.",
                            "content": "Checked all tests cleanly.\nVERDICT: PASS - verified local replay.",
                        },
                    }
                else:
                    resp = {
                        "model": body.get("model"),
                        "choices": [
                            {
                                "finish_reason": "stop",
                                "message": {
                                    "role": "assistant",
                                    "reasoning_content": "OpenAI-compat local thinking verbatim.",
                                    "content": "Completed check cleanly.\nVERDICT: PASS - verified.",
                                },
                            }
                        ],
                        "usage": {"prompt_tokens": 30, "completion_tokens": 12, "total_tokens": 42},
                    }

                out = json.dumps(resp).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)

        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def __enter__(self) -> _MockLocalModelServer:
        self.thread.start()
        return self

    def __exit__(self, *args: Any) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


class TestCheckpointReplay(unittest.TestCase):
    def test_rejects_non_loopback_endpoints(self) -> None:
        for bad in (
            "https://api.openai.com/v1/chat/completions",
            "http://10.0.0.5:11434/api/chat",
            "http://192.168.1.20:8080/v1/chat/completions",
            "ftp://127.0.0.1/api/chat",
        ):
            with self.assertRaises(ValueError):
                cr.validate_loopback_endpoint(bad)
        self.assertEqual(
            cr.validate_loopback_endpoint("http://127.0.0.1:11434/api/chat"),
            "http://127.0.0.1:11434/api/chat",
        )

    def test_replays_decision_capture_with_truncate_and_shift_disabled(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            boards_root = root / "boards"
            run_dir = boards_root / "projA" / ".teamup" / "runs" / "20261213-010101-123-codex-test"
            run_dir.mkdir(parents=True)
            prompt_bytes = b"Review the diff and return VERDICT.\n"
            (run_dir / "prompt.md").write_bytes(prompt_bytes)
            (run_dir / "reply.md").write_text("VERDICT: PASS - original", encoding="utf-8")
            (run_dir / "decisionCapture.json").write_text(
                json.dumps(
                    {
                        "decision_id": "dec-replay-001",
                        "identity": {"launch_id": run_dir.name, "agent": "codex"},
                        "served": {
                            "prompt_file": "prompt.md",
                            "prompt_sha256": hashlib.sha256(prompt_bytes).hexdigest(),
                        },
                        "execution": {"observed_model": "gpt-6.3-astra"},
                        "outcomes": {"verdict": "PASS"},
                    }
                ),
                encoding="utf-8",
            )

            store = se.StudioStore(
                db_path=root / "studio.sqlite",
                active_release_path=root / "release.json",
            )

            with _MockLocalModelServer(mode="ollama_ok") as srv:
                url = f"http://127.0.0.1:{srv.port}/api/chat"
                res = cr.run_checkpoint_replay(
                    store,
                    checkpoint_id="covenant-inklingRlProofV2",
                    endpoint_url=url,
                    model_name="qwen4-local-ckpt",
                    boards_root=boards_root,
                    benchmark_dir=root / "bench",
                    source_kind="decision_capture",
                    limit=5,
                )
                self.assertTrue(res["ok"])
                self.assertEqual(res["sourceKind"], "decision_capture")
                self.assertEqual(res["casesTotal"], 1)
                self.assertEqual(res["casesOk"], 1)
                self.assertEqual(res["casesOverflow"], 0)
                self.assertEqual(res["agreementRate"], 1.0)
                self.assertEqual(res["houseStylePassRate"], 1.0)
                self.assertTrue(res["results"][0]["promptShaVerified"])
                self.assertEqual(
                    res["results"][0]["reasoning"],
                    "Full unredacted local reasoning trace step 1.",
                )
                self.assertIn("VERDICT: PASS - verified local replay.", res["results"][0]["output"])
                self.assertIsInstance(res["results"][0]["rawResponse"], dict)
                self.assertGreater(res["results"][0]["reasoningChars"], 10)
                self.assertIn("teamup ask local", res["teamupCommand"])

                # Verify truncate=False and shift=False were strictly sent on the wire
                self.assertEqual(len(srv.requests), 1)
                sent_body = srv.requests[0]["body"]
                self.assertIs(sent_body["truncate"], False)
                self.assertIs(sent_body["shift"], False)
                self.assertIs(sent_body["options"]["truncate"], False)
                self.assertIs(sent_body["options"]["shift"], False)

            persisted = store.list_checkpoint_replays(limit=5)
            self.assertEqual(len(persisted), 1)
            self.assertEqual(persisted[0]["checkpointId"], "covenant-inklingRlProofV2")
            self.assertTrue(persisted[0]["truncateDisabled"])
            self.assertTrue(persisted[0]["shiftDisabled"])

    def test_context_overflow_fails_visibly_under_truncate_false(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = se.StudioStore(
                db_path=root / "studio.sqlite",
                active_release_path=root / "release.json",
            )
            cases = [{"caseId": "ovf-1", "prompt": "Very long prompt exceeding window"}]

            with _MockLocalModelServer(mode="overflow_http") as srv:
                res = cr.run_checkpoint_replay(
                    store,
                    checkpoint_id="ckpt-ovf",
                    endpoint_url=f"http://127.0.0.1:{srv.port}/api/chat",
                    model_name="qwen4-local",
                    boards_root=root / "boards",
                    benchmark_dir=root / "bench",
                    explicit_cases=cases,
                )
                self.assertEqual(res["casesOk"], 0)
                self.assertEqual(res["casesOverflow"], 1)
                self.assertEqual(res["results"][0]["status"], "context_overflow")
                self.assertTrue(res["results"][0]["overflowDetected"])

            with _MockLocalModelServer(mode="overflow_length") as srv2:
                res2 = cr.run_checkpoint_replay(
                    store,
                    checkpoint_id="ckpt-ovf-len",
                    endpoint_url=f"http://127.0.0.1:{srv2.port}/api/chat",
                    model_name="qwen4-local",
                    boards_root=root / "boards",
                    benchmark_dir=root / "bench",
                    explicit_cases=cases,
                )
                self.assertEqual(res2["casesOk"], 0)
                self.assertEqual(res2["casesOverflow"], 1)
                self.assertEqual(res2["results"][0]["status"], "context_overflow")


if __name__ == "__main__":
    unittest.main()
