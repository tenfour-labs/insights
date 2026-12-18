"""Tests for Anthropic thinking reader P1 fixes (claudeAiExport summaries[] + claudeCode telemetry)."""

from __future__ import annotations

import collections
import json
import sys
import unittest
from pathlib import Path

READERS_DIR = Path(__file__).resolve().parent
V2_ROOT = READERS_DIR.parent
if str(READERS_DIR) not in sys.path:
    sys.path.insert(0, str(READERS_DIR))
if str(V2_ROOT) not in sys.path:
    sys.path.insert(0, str(V2_ROOT))

import claudeAiExport  # noqa: E402
import claudeCode  # noqa: E402


class _CaptureWriter:
    def __init__(self) -> None:
        self.rows: list[dict] = []

    def add(self, **row) -> None:
        self.rows.append(row)


class TestAnthropicThinkingReaders(unittest.TestCase):
    def test_claude_ai_export_recovers_summaries_when_thinking_is_empty(self) -> None:
        writer = _CaptureWriter()
        stats = {
            "blocks": collections.Counter(),
            "unknown": collections.Counter(),
            "filled": collections.Counter(),
            "events": 0,
        }
        conv = {
            "uuid": "conv-1",
            "name": "Hidden thinking summary test",
            "created_at": "2026-11-04T23:33:00Z",
            "chat_messages": [
                {
                    "uuid": "msg-a1",
                    "sender": "assistant",
                    "created_at": "2026-11-04T23:33:07Z",
                    "content": [
                        {
                            "start_timestamp": "2026-11-04T23:33:07.902957Z",
                            "stop_timestamp": "2026-11-04T23:33:09.860118Z",
                            "type": "thinking",
                            "thinking": "",
                            "summaries": [
                                {"summary": "Running two checks in parallel."},
                                {"summary": "Choosing a query to limit output."},
                            ],
                            "cut_off": False,
                            "truncated": False,
                            "hidden": False,
                            "thinking_hidden": True,
                        },
                        {
                            "type": "thinking",
                            "thinking": "Direct visible reasoning text.",
                            "summaries": [{"summary": "Fallback should not override direct thinking."}],
                            "thinking_hidden": False,
                        },
                        {
                            "type": "thinking",
                            "thinking": "",
                            "summaries": [],
                            "thinking_hidden": True,
                        },
                    ],
                }
            ],
        }

        claudeAiExport.emit_conversation(
            writer,
            conv,
            0,
            "darrell",
            "2026-11-10",
            "exports/test/conversations.json",
            stats,
            {},
        )
        thinking_rows = [r for r in writer.rows if r["kind"] == "thinking"]
        self.assertEqual(len(thinking_rows), 3)

        # Row 0: blank thinking + populated summaries[] -> recovered text + textSource=summaries + verbatim content_json
        r0 = thinking_rows[0]
        self.assertEqual(r0["text"], "Running two checks in parallel.\nChoosing a query to limit output.")
        f0 = json.loads(r0["source_flags"])
        self.assertEqual(f0["textSource"], "summaries")
        self.assertTrue(f0["thinking_hidden"])
        raw0 = json.loads(r0["content_json"])
        self.assertEqual(raw0["thinking"], "")
        self.assertEqual(len(raw0["summaries"]), 2)

        # Row 1: non-empty thinking wins over summaries[] and omits textSource
        r1 = thinking_rows[1]
        self.assertEqual(r1["text"], "Direct visible reasoning text.")
        f1 = json.loads(r1["source_flags"])
        self.assertNotIn("textSource", f1)

        # Row 2: both empty -> remains empty string
        r2 = thinking_rows[2]
        self.assertEqual(r2["text"], "")
        f2 = json.loads(r2["source_flags"])
        self.assertNotIn("textSource", f2)

    def test_claude_code_preserves_thinking_telemetry_and_usage_tokens(self) -> None:
        stats = {
            "types": collections.Counter(),
            "unknownTypes": collections.Counter(),
            "unknownBlocks": collections.Counter(),
        }
        rec = {
            "type": "assistant",
            "uuid": "u-1",
            "parentUuid": "u-0",
            "timestamp": "2026-12-13T01:00:00Z",
            "cwd": "/Users/example/projects/active/corpus-warehouse",
            "gitBranch": "main",
            "sessionId": "sess-1",
            "entrypoint": "sdk-cli",
            "thinkingDisplay": "summarized",
            "thinkingDurationMs": 4238,
            "effort": "max",
            "perTurnEffort": "max",
            "requestedModel": "claude-fable-5-2",
            "requestId": "req_011ChTch4UDaLNVDqPrtftr4",
            "requestRef": "11111111-2222-3333-4444-555555555504",
            "apiBlockIndex": 0,
            "message": {
                "id": "msg_01ABC",
                "role": "assistant",
                "model": "claude-fable-5-2",
                "stop_reason": "end_turn",
                "usage": {
                    "input_tokens": 2,
                    "output_tokens": 1364,
                    "output_tokens_details": {"thinking_tokens": 453},
                },
                "content": [
                    {"type": "thinking", "thinking": "Inspecting schema.", "signature": "CAQS_raw_blob"},
                    {"type": "redacted_thinking", "data": "opaque_redacted_bytes"},
                    {"type": "text", "text": "Done."},
                ],
            },
        }
        rows = claudeCode.record_rows(rec, "sess-1", {}, stats)
        self.assertEqual(len(rows), 3)
        thinking_row = rows[0]
        self.assertEqual(thinking_row["kind"], "thinking")
        self.assertEqual(thinking_row["text"], "Inspecting schema.")
        self.assertEqual(thinking_row["content_json"]["signature"], "CAQS_raw_blob")
        fl = thinking_row["flags"]
        self.assertEqual(fl["thinkingDisplay"], "summarized")
        self.assertEqual(fl["thinkingDurationMs"], 4238)
        self.assertEqual(fl["effort"], "max")
        self.assertEqual(fl["perTurnEffort"], "max")
        self.assertEqual(fl["requestedModel"], "claude-fable-5-2")
        self.assertEqual(fl["requestId"], "req_011ChTch4UDaLNVDqPrtftr4")
        self.assertEqual(fl["requestRef"], "11111111-2222-3333-4444-555555555504")
        self.assertEqual(fl["apiBlockIndex"], 0)
        self.assertEqual(fl["thinkingTokens"], 453)
        self.assertEqual(fl["usage"]["output_tokens_details"]["thinking_tokens"], 453)

        # Redacted thinking keeps opaque raw data verbatim
        redacted_row = rows[1]
        self.assertEqual(redacted_row["kind"], "thinking")
        self.assertEqual(redacted_row["content_json"]["data"], "opaque_redacted_bytes")


if __name__ == "__main__":
    unittest.main()
