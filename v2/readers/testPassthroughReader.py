"""Unit tests for v2/readers/passthrough.py (Anthropic, OpenAI/ChatGPT, legacy SSE, and lake tie-breaks)."""

from __future__ import annotations

import collections
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(__file__))
import passthrough as pt_reader


class _CaptureWriter:
    def __init__(self, product: str) -> None:
        self.product = product
        self.rows: list[dict] = []

    def add(self, **row) -> None:
        row["product"] = self.product
        self.rows.append(row)


class PassthroughReaderTest(unittest.TestCase):
    def test_anthropic_streaming_thinking_signature_redacted_tool_and_interrupt(self) -> None:
        sig_a = "CAQS_VERBATIM_SIGNATURE_PART_1_"
        sig_b = "PART_2_" + ("S" * 180)
        redacted_data = "REDACTED_VERBATIM_PAYLOAD_" + ("R" * 200)
        partial_thought = "Partial reasoning captured right before mid-stream disconnect."

        lines = [
            {
                "seq": 1,
                "ts_utc": "2026-12-14T05:00:00.000Z",
                "run_id": "open",
                "launch_id": "launch-claude-01",
                "request_id": "req_1",
                "provider": "anthropic",
                "kind": "request",
                "sha256": "aaa",
                "byte_offset": 0,
                "payload": {
                    "method": "POST",
                    "path": "/anthropic/v1/messages",
                    "headers": {"x-api-key": "[REDACTED_CREDENTIAL]"},
                    "request_bytes": 1200,
                    "body_json": {
                        "model": "claude-fable-5-2",
                        "stream": True,
                        "thinking": {"type": "adaptive"},
                        "messages": [{"role": "user", "content": "Hello"}],
                    },
                },
            },
            {
                "seq": 2,
                "ts_utc": "2026-12-14T05:00:01.000Z",
                "run_id": "open",
                "launch_id": "launch-claude-01",
                "request_id": "req_1",
                "provider": "anthropic",
                "kind": "sse_delta",
                "payload": {
                    "sse_event": "content_block_start",
                    "data_json": {"type": "content_block_start", "index": 0, "content_block": {"type": "thinking", "thinking": ""}},
                },
            },
            {
                "seq": 3,
                "ts_utc": "2026-12-14T05:00:01.100Z",
                "run_id": "open",
                "launch_id": "launch-claude-01",
                "request_id": "req_1",
                "provider": "anthropic",
                "kind": "thinking_delta",
                "payload": {
                    "sse_event": "content_block_delta",
                    "data_json": {"type": "content_block_delta", "index": 0, "delta": {"type": "thinking_delta", "thinking": "Step one. "}},
                },
            },
            {
                "seq": 4,
                "ts_utc": "2026-12-14T05:00:01.200Z",
                "run_id": "open",
                "launch_id": "launch-claude-01",
                "request_id": "req_1",
                "provider": "anthropic",
                "kind": "thinking_delta",
                "payload": {
                    "sse_event": "content_block_delta",
                    "data_json": {"type": "content_block_delta", "index": 0, "delta": {"type": "thinking_delta", "thinking": "Step two."}},
                },
            },
            {
                "seq": 5,
                "ts_utc": "2026-12-14T05:00:01.300Z",
                "run_id": "open",
                "launch_id": "launch-claude-01",
                "request_id": "req_1",
                "provider": "anthropic",
                "kind": "opaque_blob",
                "payload": {
                    "sse_event": "content_block_delta",
                    "data_json": {"type": "content_block_delta", "index": 0, "delta": {"type": "signature_delta", "signature": sig_a}},
                },
            },
            {
                "seq": 6,
                "ts_utc": "2026-12-14T05:00:01.350Z",
                "run_id": "open",
                "launch_id": "launch-claude-01",
                "request_id": "req_1",
                "provider": "anthropic",
                "kind": "opaque_blob",
                "payload": {
                    "sse_event": "content_block_delta",
                    "data_json": {"type": "content_block_delta", "index": 0, "delta": {"type": "signature_delta", "signature": sig_b}},
                },
            },
            {
                "seq": 7,
                "ts_utc": "2026-12-14T05:00:01.400Z",
                "run_id": "open",
                "launch_id": "launch-claude-01",
                "request_id": "req_1",
                "provider": "anthropic",
                "kind": "opaque_blob",
                "payload": {
                    "sse_event": "content_block_start",
                    "data_json": {"type": "content_block_start", "index": 1, "content_block": {"type": "redacted_thinking", "data": redacted_data}},
                },
            },
            {
                "seq": 8,
                "ts_utc": "2026-12-14T05:00:01.500Z",
                "run_id": "open",
                "launch_id": "launch-claude-01",
                "request_id": "req_1",
                "provider": "anthropic",
                "kind": "sse_delta",
                "payload": {
                    "sse_event": "content_block_start",
                    "data_json": {"type": "content_block_start", "index": 2, "content_block": {"type": "tool_use", "id": "toolu_01", "name": "Read", "input": {}}},
                },
            },
            {
                "seq": 9,
                "ts_utc": "2026-12-14T05:00:01.550Z",
                "run_id": "open",
                "launch_id": "launch-claude-01",
                "request_id": "req_1",
                "provider": "anthropic",
                "kind": "sse_delta",
                "payload": {
                    "sse_event": "content_block_delta",
                    "data_json": {"type": "content_block_delta", "index": 2, "delta": {"type": "input_json_delta", "partial_json": '{"file_path":"/tmp/x"}'}},
                },
            },
            {
                "seq": 10,
                "ts_utc": "2026-12-14T05:00:02.000Z",
                "run_id": "open",
                "launch_id": "launch-claude-01",
                "request_id": "req_1",
                "provider": "anthropic",
                "kind": "response_done",
                "payload": {"status": 200, "response_bytes": 900, "sse_events_count": 8},
            },
            # Second request: mid-stream disconnect during thinking
            {
                "seq": 11,
                "ts_utc": "2026-12-14T05:00:03.000Z",
                "run_id": "open",
                "launch_id": "launch-claude-01",
                "request_id": "req_2",
                "provider": "anthropic",
                "kind": "thinking_delta",
                "payload": {
                    "sse_event": "content_block_delta",
                    "data_json": {"type": "content_block_delta", "index": 0, "delta": {"type": "thinking_delta", "thinking": partial_thought}},
                },
            },
            {
                "seq": 12,
                "ts_utc": "2026-12-14T05:00:04.000Z",
                "run_id": "open",
                "launch_id": "launch-claude-01",
                "request_id": "req_2",
                "provider": "anthropic",
                "kind": "stream_interrupted",
                "payload": {"reason": "BrokenPipeError"},
            },
        ]

        with tempfile.TemporaryDirectory() as td:
            fp = Path(td) / "passthrough.jsonl"
            fp.write_text("\n".join(json.dumps(x) for x in lines) + "\n", encoding="utf-8")
            writers = {"claudePassthrough": _CaptureWriter("claudePassthrough")}
            stats = collections.Counter()
            res = pt_reader.emit_journal(
                {"key": "launch-claude-01", "path": str(fp), "from_lake": True, "copies": 1, "cwd": None},
                writers,
                stats,
            )
            self.assertEqual(res["product"], "claudePassthrough")
            rows = writers["claudePassthrough"].rows

            # Never emits role='user' so human_messages cannot double-count
            self.assertEqual([r for r in rows if r["role"] == "user"], [])

            thinking = [r for r in rows if r["kind"] == "thinking"]
            self.assertEqual(len(thinking), 3)
            # Block 0: full concatenated thinking + verbatim signature
            self.assertEqual(thinking[0]["text"], "Step one. Step two.")
            self.assertEqual(json.loads(thinking[0]["content_json"])["signature"], sig_a + sig_b)
            # Block 1: redacted_thinking data verbatim
            self.assertEqual(json.loads(thinking[1]["content_json"])["data"], redacted_data)
            # req_2: partial thought salvaged before BrokenPipeError
            self.assertEqual(thinking[2]["text"], partial_thought)
            self.assertTrue(json.loads(thinking[2]["source_flags"]).get("stream_interrupted"))

            # Interrupt row emitted
            interrupts = [r for r in rows if r["kind"] == "interrupt"]
            self.assertEqual(len(interrupts), 1)
            self.assertIn("BrokenPipeError", interrupts[0]["text"])

            # Tool call reconstructed
            tools = [r for r in rows if r["kind"] == "tool_call"]
            self.assertEqual(len(tools), 1)
            self.assertIn("Read", tools[0]["text"])
            self.assertIn("/tmp/x", tools[0]["text"])

    def test_openai_responses_dedupes_completed_opaque_blob_and_parses_legacy_body_raw(self) -> None:
        enc_1 = "gAAAAABrWireBlobOne" + ("E" * 240)
        enc_legacy = "gAAAAABrLegacyBodyRawBlob" + ("L" * 240)
        legacy_sse = (
            'event: response.reasoning_summary_text.done\n'
            'data: {"type":"response.reasoning_summary_text.done","item_id":"rs_leg","summary_index":0,"text":"**Legacy proof**"}\n\n'
            'event: response.output_item.done\n'
            f'data: {{"type":"response.output_item.done","item":{{"type":"reasoning","id":"rs_leg","summary":[{{"type":"summary_text","text":"**Legacy proof**"}}],"encrypted_content":"{enc_legacy}"}}}}\n\n'
        )
        lines = [
            {
                "seq": 1,
                "ts_utc": "2026-12-14T05:15:09.000Z",
                "launch_id": "launch-astra-01",
                "request_id": "req_a",
                "provider": "chatgpt",
                "kind": "request",
                "payload": {
                    "method": "POST",
                    "path": "/chatgpt/backend-api/codex/responses",
                    "body_json": {
                        "model": "gpt-6.3-astra",
                        "reasoning": {"effort": "disabled", "summary": "detailed"},
                        "include": ["reasoning.encrypted_content"],
                    },
                },
            },
            {
                "seq": 2,
                "ts_utc": "2026-12-14T05:15:10.000Z",
                "launch_id": "launch-astra-01",
                "request_id": "req_a",
                "provider": "chatgpt",
                "kind": "thinking_delta",
                "payload": {
                    "data_json": {"type": "response.reasoning_summary_text.delta", "item_id": "rs_01", "summary_index": 0, "delta": "**Checking power**"},
                },
            },
            {
                "seq": 3,
                "ts_utc": "2026-12-14T05:15:10.050Z",
                "launch_id": "launch-astra-01",
                "request_id": "req_a",
                "provider": "chatgpt",
                "kind": "thinking_delta",
                "payload": {
                    "data_json": {"type": "response.reasoning_summary_text.done", "item_id": "rs_01", "summary_index": 0, "text": "**Checking power**"},
                },
            },
            {
                "seq": 4,
                "ts_utc": "2026-12-14T05:15:10.100Z",
                "launch_id": "launch-astra-01",
                "request_id": "req_a",
                "provider": "chatgpt",
                "kind": "opaque_blob",
                "payload": {
                    "data_json": {
                        "type": "response.output_item.done",
                        "item": {
                            "type": "reasoning",
                            "id": "rs_01",
                            "summary": [{"type": "summary_text", "text": "**Checking power**"}],
                            "encrypted_content": enc_1,
                        },
                    },
                },
            },
            # response.completed repeats the same rs_01 blob; must NOT emit a duplicate thinking row
            {
                "seq": 5,
                "ts_utc": "2026-12-14T05:15:10.200Z",
                "launch_id": "launch-astra-01",
                "request_id": "req_a",
                "provider": "chatgpt",
                "kind": "opaque_blob",
                "payload": {
                    "data_json": {
                        "type": "response.completed",
                        "response": {
                            "model": "gpt-6.3-astra",
                            "output": [
                                {
                                    "type": "reasoning",
                                    "id": "rs_01",
                                    "summary": [{"type": "summary_text", "text": "**Checking power**"}],
                                    "encrypted_content": enc_1,
                                }
                            ],
                        },
                    },
                },
            },
            # Legacy unsplit body_raw SSE capture
            {
                "seq": 6,
                "ts_utc": "2026-12-14T05:15:11.000Z",
                "launch_id": "launch-astra-01",
                "request_id": "req_legacy",
                "provider": "custom:chatgpt",
                "kind": "response_done",
                "payload": {"status": 200, "sse_events_count": 0, "body_raw": legacy_sse},
            },
        ]

        with tempfile.TemporaryDirectory() as td:
            fp = Path(td) / "passthrough.jsonl"
            fp.write_text("\n".join(json.dumps(x) for x in lines) + "\n", encoding="utf-8")
            writers = {"codexPassthrough": _CaptureWriter("codexPassthrough")}
            stats = collections.Counter()
            res = pt_reader.emit_journal(
                {"key": "launch-astra-01", "path": str(fp), "from_lake": False, "copies": 1, "cwd": None},
                writers,
                stats,
            )
            self.assertEqual(res["product"], "codexPassthrough")
            thinking = [r for r in writers["codexPassthrough"].rows if r["kind"] == "thinking"]
            self.assertEqual(len(thinking), 2)
            self.assertEqual(thinking[0]["text"], "**Checking power**")
            self.assertEqual(json.loads(thinking[0]["content_json"])["encrypted_content"], enc_1)
            self.assertEqual(thinking[1]["text"], "**Legacy proof**")
            self.assertEqual(json.loads(thinking[1]["content_json"])["encrypted_content"], enc_legacy)

    def test_sealed_lake_preferred_over_live_copy_on_size_tie(self) -> None:
        win = pt_reader.select_winning_copy(
            [
                (1024, 1, "/live/passthrough/run1/passthrough.jsonl"),
                (1024, 0, "/lake/raw/20261214/macLive/passthroughJournals/run1/passthrough.jsonl"),
            ]
        )
        self.assertEqual(win[1], 0)
        self.assertIn("/lake/raw/", win[2])

    def test_flattened_capture_raw_filename_matches_nested_live_identity(self) -> None:
        lake_key, _ = pt_reader._journal_identity(
            "/Users/example/data/aiCorpus/lake/raw/20261214_livePassthrough/macLive/passthroughJournals/"
            "projects__active__corpus-warehouse__.teamup__passthrough__20261213-221509-6454-codex-round2DebateBrief__passthrough.jsonl"
        )
        live_key, _ = pt_reader._journal_identity(
            "/Users/example/projects/active/corpus-warehouse/.teamup/passthrough/"
            "20261213-221509-6454-codex-round2DebateBrief/passthrough.jsonl"
        )
        self.assertEqual(lake_key, "20261213-221509-6454-codex-round2DebateBrief")
        self.assertEqual(lake_key, live_key)

        lake_proof_key, _ = pt_reader._journal_identity(
            "/Users/example/data/aiCorpus/lake/raw/20261214_livePassthrough/macLive/passthroughJournals/"
            "data__aiCorpus__live__passthrough__codex01774Wire_1797131047__passthrough.jsonl"
        )
        live_proof_key, _ = pt_reader._journal_identity(
            "/Users/example/data/aiCorpus/live/passthrough/codex01774Wire_1797131047/passthrough.jsonl"
        )
        self.assertEqual(lake_proof_key, "codex01774Wire_1797131047")
        self.assertEqual(lake_proof_key, live_proof_key)


if __name__ == "__main__":
    unittest.main()
