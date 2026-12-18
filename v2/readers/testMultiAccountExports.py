"""Unit tests for multi-account export capture and readers (OpenAI, Anthropic split zips, Claude Code Cloud, Google Takeout)."""

from __future__ import annotations

import collections
import json
import os
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

READERS_DIR = Path(__file__).resolve().parent
V2_ROOT = READERS_DIR.parent
LAKE_DIR = V2_ROOT / "lake"
for _p in (str(READERS_DIR), str(LAKE_DIR), str(V2_ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import captureRaw  # noqa: E402
import chatgptExport  # noqa: E402
import claudeAiExport  # noqa: E402
import claudeCodeCloud  # noqa: E402
import common  # noqa: E402


def _write_zip(path: Path, members: dict[str, bytes | str | dict | list]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, val in members.items():
            if isinstance(val, (dict, list)):
                raw = json.dumps(val).encode("utf-8")
            elif isinstance(val, str):
                raw = val.encode("utf-8")
            else:
                raw = val
            zf.writestr(name, raw)


class _CaptureEventWriter:
    instances: list["_CaptureEventWriter"] = []

    def __init__(self, product: str, name: str | None = None, **_kwargs) -> None:
        self.product = product
        self.name = name or product
        self.rows: list[dict] = []
        _CaptureEventWriter.instances.append(self)

    def add(self, **row) -> None:
        self.rows.append(row)

    def close(self) -> int:
        return len(self.rows)


class MultiAccountExportPipelineTest(unittest.TestCase):
    def test_capture_raw_preserves_multi_account_drop_folders_without_collision(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            lake = root / "lake"

            dl = home / "Downloads" / "exports20261213"
            _write_zip(dl / "openai" / "darrellday7" / "export.zip", {"user.json": {"email": "a@example.com"}})
            _write_zip(dl / "openai" / "fargradient" / "export.zip", {"user.json": {"email": "b@example.com"}})
            _write_zip(dl / "anthropic" / "darrelljday7" / "conversations-000.zip", {"conversations.json": []})
            _write_zip(dl / "anthropic" / "fargradient" / "conversations-000.zip", {"conversations.json": []})
            _write_zip(dl / "googleTakeout" / "fargradient" / "takeout-20261213.zip", {"Takeout/My Activity/Gemini Apps/MyActivity.json": []})

            with (
                mock.patch.object(captureRaw, "HOME", str(home)),
                mock.patch.object(captureRaw, "LAKE", str(lake)),
            ):
                captureRaw.main([
                    "20261213_multiTest",
                    "exportArchives/openaiAccountExports",
                    "exportArchives/anthropicAccountExports",
                    "exportArchives/googleTakeoutExports",
                ])

            snap_dir = lake / "raw" / "20261213_multiTest" / "exportArchives"
            openai_files = sorted(p.name for p in (snap_dir / "openaiAccountExports").iterdir())
            anth_files = sorted(p.name for p in (snap_dir / "anthropicAccountExports").iterdir())
            google_files = sorted(p.name for p in (snap_dir / "googleTakeoutExports").iterdir())

            self.assertEqual(len(openai_files), 2)
            self.assertIn("Downloads__exports20261213__openai__darrellday7__export.zip", openai_files)
            self.assertIn("Downloads__exports20261213__openai__fargradient__export.zip", openai_files)

            self.assertEqual(len(anth_files), 2)
            self.assertIn("Downloads__exports20261213__anthropic__darrelljday7__conversations-000.zip", anth_files)
            self.assertIn("Downloads__exports20261213__anthropic__fargradient__conversations-000.zip", anth_files)

            self.assertEqual(google_files, ["Downloads__exports20261213__googleTakeout__fargradient__takeout-20261213.zip"])
            subprocess.run(["chmod", "-R", "u+w", str(lake)], check=True)

    def test_chatgpt_export_isolates_three_same_day_accounts_feedback_and_group_chats(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            snap_dir = root / "lake" / "raw" / "20261213_multi" / "exportArchives" / "openaiAccountExports"

            def _conv(cid: str, prompt: str, thought: str, ts: float) -> dict:
                return {
                    "id": cid,
                    "conversation_id": cid,
                    "title": f"Chat {cid}",
                    "create_time": ts,
                    "update_time": ts + 10,
                    "current_node": "n2",
                    "mapping": {
                        "n1": {
                            "id": "n1",
                            "parent": None,
                            "children": ["n2"],
                            "message": {
                                "id": "n1",
                                "author": {"role": "user"},
                                "create_time": ts,
                                "content": {"content_type": "text", "parts": [prompt]},
                            },
                        },
                        "n2": {
                            "id": "n2",
                            "parent": "n1",
                            "children": [],
                            "message": {
                                "id": "n2",
                                "author": {"role": "assistant"},
                                "create_time": ts + 5,
                                "content": {"content_type": "thoughts", "thoughts": [{"summary": "S", "content": thought}]},
                            },
                        },
                    },
                }

            # 3 distinct accounts exported on the exact same day (same Downloads__ prefix!)
            _write_zip(
                snap_dir / "Downloads__exports20261213__openai__acctA__8aaa-2026-12-13-01-00-00-a.zip",
                {
                    "user.json": {"email": "acctA@example.com"},
                    "conversations-000.json": [_conv("conv-a1", "hello A", "think A", 1765600000.0)],
                    "message_feedback.json": [{"id": "fb-a1", "conversation_id": "conv-a1", "rating": "thumbsUp", "create_time": 1765600010.0}],
                    "group_chats.json": {"chats": [{"id": "gc-a1", "name": "Group A", "created_at": 1765600000.0, "members": ["u1"], "messages": [{"id": "gm-1", "role": "user", "text": "hi group A", "created_at": 1765600001.0}]}]},
                },
            )
            # Second newer snapshot for acctA to verify group chat dedupe
            snap2_dir = root / "lake" / "raw" / "20261214_multi" / "exportArchives" / "openaiAccountExports"
            _write_zip(
                snap2_dir / "Downloads__exports20261214__openai__acctA__8aaa-2026-12-14-01-00-00-a2.zip",
                {
                    "user.json": {"email": "acctA@example.com"},
                    "conversations-000.json": [_conv("conv-a1", "hello A", "think A", 1765600000.0)],
                    "message_feedback.json": [{"id": "fb-a1", "conversation_id": "conv-a1", "rating": "thumbsUp", "create_time": 1765600010.0}],
                    "group_chats.json": {"chats": [{"id": "gc-a1", "name": "Group A v2", "created_at": 1765600000.0, "members": ["u1"], "messages": [{"id": "gm-1", "role": "user", "text": "hi group A", "created_at": 1765600001.0}, {"id": "gm-2", "role": "assistant", "text": "reply A", "created_at": 1765600002.0}]}]},
                },
            )
            _write_zip(
                snap_dir / "Downloads__exports20261213__openai__acctB__9bbb-2026-12-13-01-00-00-b.zip",
                {
                    "user.json": {"email": "acctB@example.com"},
                    "conversations.json": [_conv("conv-b1", "hello B", "think B", 1765600100.0)],
                    "message_feedback.json": [{"id": "fb-b1", "conversation_id": "conv-b1", "rating": "thumbsDown", "create_time": 1765600110.0}],
                },
            )
            _write_zip(
                snap_dir / "Downloads__exports20261213__openai__acctC__0ccc-2026-12-13-01-00-00-c.zip",
                {
                    "user.json": {"email": "acctC@example.com"},
                    "conversations-000.json": [_conv("conv-c1", "hello C", "think C", 1765600200.0)],
                },
            )
            # Files-only zip (like openAI_darrell.jday_files.zip) must be skipped cleanly
            _write_zip(
                snap_dir / "Downloads__openAI_acctB_files.zip",
                {"notes.txt": "uploaded attachment only"},
            )

            (root / "warehouse" / "reports").mkdir(parents=True, exist_ok=True)
            _CaptureEventWriter.instances.clear()

            with (
                mock.patch.object(common, "ROOT", str(root)),
                mock.patch.object(chatgptExport, "ROOT", str(root)),
                mock.patch.object(chatgptExport, "RAW", str(root / "lake" / "raw" / "20261110")),
                mock.patch.object(chatgptExport, "FOLDER_GLOB", str(root / "lake/raw/20261110/none/*.json")),
                mock.patch.object(chatgptExport, "ZIP_GLOB", str(root / "lake/raw/*/exportArchives/openaiAccountExports/*.zip")),
                mock.patch.object(chatgptExport, "ZIP_DEEP_GLOB", str(root / "lake/raw/*/exportArchives/openaiAccountExports/**/*.zip")),
                mock.patch.object(chatgptExport, "EventWriter", _CaptureEventWriter),
            ):
                chatgptExport.main()

            rows = _CaptureEventWriter.instances[0].rows
            # Verify all 3 accounts attributed cleanly on conversations, thinking, feedback, and group chats
            conv_accts = {r["session_id"]: r["account"] for r in rows if r["kind"] == "thinking"}
            self.assertEqual(conv_accts, {
                "conv-a1": "acctA@example.com",
                "conv-b1": "acctB@example.com",
                "conv-c1": "acctC@example.com",
            })
            fb_accts = {r["native_id"]: r["account"] for r in rows if r["kind"] == "feedback"}
            self.assertEqual(fb_accts, {
                "fb-a1": "acctA@example.com",
                "fb-b1": "acctB@example.com",
            })
            gc_msgs = [r for r in rows if r["session_id"] == "groupchat-gc-a1" and r["kind"] == "message"]
            self.assertEqual(len(gc_msgs), 2)
            self.assertTrue(all(r["account"] == "acctA@example.com" for r in gc_msgs))
            # Zero duplicate event_ids
            eids = [r["event_id"] for r in rows]
            self.assertEqual(len(eids), len(set(eids)))

    def test_claude_ai_export_groups_split_zips_multipart_convs_and_redacted_thinking(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            snap_dir = root / "lake" / "raw" / "20261213_multi" / "exportArchives" / "anthropicAccountExports"

            # Account 1: split zips including TWO conversations parts + frames + claude_code_cloud
            _write_zip(
                snap_dir / "Downloads__exports20261213__anthropic__acct1__light_metadata-000.zip",
                {"users.json": [{"uuid": "u-acct1", "email_address": "acct1@example.com"}]},
            )
            _write_zip(
                snap_dir / "Downloads__exports20261213__anthropic__acct1__conversations-000.zip",
                {
                    "conversations.json": [
                        {
                            "uuid": "c-acct1-part0",
                            "name": "Part 0",
                            "created_at": "2026-12-12T10:00:00Z",
                            "chat_messages": [
                                {
                                    "uuid": "m-1",
                                    "sender": "assistant",
                                    "created_at": "2026-12-12T10:00:05Z",
                                    "content": [
                                        {"type": "thinking", "thinking": "", "summaries": [{"summary": "Recovered summary"}]},
                                        {"type": "redacted_thinking", "data": "OPAQUE_REDACTED_PAYLOAD_12345"},
                                        {"type": "text", "text": "Answer 0"},
                                    ],
                                }
                            ],
                        }
                    ]
                },
            )
            _write_zip(
                snap_dir / "Downloads__exports20261213__anthropic__acct1__conversations-001.zip",
                {
                    "conversations.json": [
                        {
                            "uuid": "c-acct1-part1",
                            "name": "Part 1",
                            "created_at": "2026-12-12T11:00:00Z",
                            "chat_messages": [
                                {"uuid": "m-2", "sender": "human", "created_at": "2026-12-12T11:00:01Z", "text": "Hello part 1", "content": [{"type": "text", "text": "Hello part 1"}]}
                            ],
                        }
                    ]
                },
            )
            _write_zip(
                snap_dir / "Downloads__exports20261213__anthropic__acct1__frames-000.zip",
                {"artifacts/a/versions/1.html": "<html/>"},
            )
            _write_zip(
                snap_dir / "Downloads__exports20261213__anthropic__acct1__claude_code_cloud-000.zip",
                {"claude_code_cloud/agents.json": {"claude_code_cloud": []}},
            )

            # Account 2: split zips with distinct email
            _write_zip(
                snap_dir / "Downloads__exports20261213__anthropic__acct2__light_metadata-000.zip",
                {"users.json": [{"uuid": "u-acct2", "email_address": "acct2@example.com"}]},
            )
            _write_zip(
                snap_dir / "Downloads__exports20261213__anthropic__acct2__conversations-000.zip",
                {
                    "conversations.json": [
                        {
                            "uuid": "c-acct2-only",
                            "name": "Acct2 chat",
                            "created_at": "2026-12-13T01:00:00Z",
                            "chat_messages": [
                                {"uuid": "m-3", "sender": "human", "created_at": "2026-12-13T01:00:01Z", "text": "Hi from acct2", "content": [{"type": "text", "text": "Hi from acct2"}]}
                            ],
                        }
                    ]
                },
            )

            with (
                mock.patch.object(common, "ROOT", str(root)),
                mock.patch.object(claudeAiExport, "ROOT", str(root)),
            ):
                dyn = claudeAiExport.discover_dynamic_exports(str(root))
                self.assertEqual(len(dyn), 2)
                by_acct = {}
                for label, copies in dyn:
                    zc = copies[0]
                    self.assertIn("users.json", zc.names)
                    users = json.loads(zc.read("users.json"))
                    by_acct[users[0]["email_address"]] = (label, zc)
                self.assertEqual(set(by_acct.keys()), {"acct1@example.com", "acct2@example.com"})
                # Both conversations-000 and conversations-001 must survive inside acct1's ZipCopy
                acct1_convs = [n for n in by_acct["acct1@example.com"][1].names if claudeAiExport.category(n) == "conversations"]
                self.assertEqual(len(acct1_convs), 2)

                # Verify redacted_thinking emits kind='thinking' with verbatim data
                writer = _CaptureEventWriter("claudeAi")
                stats = {
                    "blocks": collections.Counter(),
                    "unknown": collections.Counter(),
                    "filled": collections.Counter(),
                    "events": 0,
                }
                c0 = json.loads(by_acct["acct1@example.com"][1].read(acct1_convs[0]))[0]
                if c0["uuid"] != "c-acct1-part0":
                    c0 = json.loads(by_acct["acct1@example.com"][1].read(acct1_convs[1]))[0]
                claudeAiExport.emit_conversation(writer, c0, 0, "acct1@example.com", "2026-12-13", "raw/test!conversations.json", stats, {})
                think_rows = [r for r in writer.rows if r["kind"] == "thinking"]
                self.assertEqual(len(think_rows), 2)
                self.assertEqual(think_rows[0]["text"], "Recovered summary")
                self.assertEqual(json.loads(think_rows[1]["content_json"])["data"], "OPAQUE_REDACTED_PAYLOAD_12345")

    def test_claude_code_cloud_dedupes_snapshots_resolves_sibling_account_and_keeps_thinking(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            old_dir = root / "lake" / "raw" / "20261110" / "exportArchives" / "anthropicAccountExports"
            new_dir = root / "lake" / "raw" / "20261213" / "exportArchives" / "anthropicAccountExports"

            # Older zip has cse_shared (v1) + cse_old_only
            _write_zip(
                old_dir / "Downloads__exports20261110__anthropic__acct1__claude_code_cloud-000.zip",
                {
                    "claude_code_cloud/channels/memberships.json": {"claude_code_cloud": [{"channel_id": "ch-1", "account_uuid": "uuid-acct1"}]},
                    "claude_code_cloud/channel_session_transcripts.json": {
                        "claude_code_cloud": [
                            {"session_id": "cse_shared", "created_at": "2026-11-01T00:00:00Z", "role": "assistant", "content": [{"type": "text", "text": "old version"}]},
                            {"session_id": "cse_old_only", "created_at": "2026-10-01T00:00:00Z", "role": "assistant", "content": [{"type": "text", "text": "preserved old"}]},
                        ]
                    },
                },
            )
            # Newer zip for acct1 has cse_shared (v2 with thinking summary + redacted_thinking)
            _write_zip(
                new_dir / "Downloads__exports20261213__anthropic__acct1__claude_code_cloud-000.zip",
                {
                    "claude_code_cloud/channels/memberships.json": {"claude_code_cloud": [{"channel_id": "ch-1", "account_uuid": "uuid-acct1"}]},
                    "claude_code_cloud/channel_session_transcripts.json": {
                        "claude_code_cloud": [
                            {
                                "session_id": "cse_shared",
                                "created_at": "2026-12-12T00:00:00Z",
                                "role": "assistant",
                                "content": [
                                    {"type": "thinking", "thinking": "", "summaries": [{"summary": "Cloud step 1"}], "signature": "SIG_CLOUD_RAW"},
                                    {"type": "redacted_thinking", "data": "REDACT_CLOUD_RAW"},
                                    {"type": "text", "text": "new version"},
                                ],
                            }
                        ]
                    },
                },
            )
            # Newer zip for acct2 has empty memberships -> resolves via sibling light_metadata-000.zip
            _write_zip(
                new_dir / "Downloads__exports20261213__anthropic__acct2__light_metadata-000.zip",
                {"users.json": [{"uuid": "uuid-acct2", "email_address": "acct2@example.com"}]},
            )
            _write_zip(
                new_dir / "Downloads__exports20261213__anthropic__acct2__claude_code_cloud-000.zip",
                {
                    "claude_code_cloud/channels/memberships.json": {"claude_code_cloud": []},
                    "claude_code_cloud/channel_session_transcripts.json": {
                        "claude_code_cloud": [
                            {"session_id": "cse_acct2", "created_at": "2026-12-13T00:00:00Z", "role": "user", "content": [{"type": "text", "text": "acct2 cloud prompt"}]}
                        ]
                    },
                },
            )

            _CaptureEventWriter.instances.clear()
            with (
                mock.patch.object(common, "ROOT", str(root)),
                mock.patch.object(claudeCodeCloud, "ROOT", str(root)),
                mock.patch.object(claudeCodeCloud, "REPORTS", str(root / "warehouse" / "reports")),
                mock.patch.object(claudeCodeCloud, "ZIPS", str(root / "lake/raw/20261110/none/*.zip")),
                mock.patch.object(claudeCodeCloud, "DYN_ZIPS", str(root / "lake/raw/*/exportArchives/*/*claude_code_cloud*.zip")),
                mock.patch.object(claudeCodeCloud, "DYN_DEEP_ZIPS", str(root / "lake/raw/*/exportArchives/**/*claude_code_cloud*.zip")),
                mock.patch.object(claudeCodeCloud, "EventWriter", _CaptureEventWriter),
            ):
                claudeCodeCloud.main()

            rows = _CaptureEventWriter.instances[0].rows
            eids = [r["event_id"] for r in rows]
            self.assertEqual(len(eids), len(set(eids)), "duplicate event_ids emitted across snapshots")

            by_sess = collections.defaultdict(list)
            for r in rows:
                by_sess[r["session_id"]].append(r)

            self.assertEqual(set(by_sess.keys()), {"cse_shared", "cse_old_only", "cse_acct2"})
            # cse_shared must come from newest snapshot (20261213), with thinking summary + verbatim opaque blobs
            shared_texts = [r["text"] for r in by_sess["cse_shared"] if r["kind"] == "message"]
            self.assertEqual(shared_texts, ["new version"])
            shared_think = [r for r in by_sess["cse_shared"] if r["kind"] == "thinking"]
            self.assertEqual(len(shared_think), 2)
            self.assertEqual(shared_think[0]["text"], "Cloud step 1")
            self.assertEqual(json.loads(shared_think[0]["content_json"])["signature"], "SIG_CLOUD_RAW")
            self.assertEqual(json.loads(shared_think[1]["content_json"])["data"], "REDACT_CLOUD_RAW")
            # acct2 resolved cleanly from sibling light_metadata-000.zip
            self.assertEqual(by_sess["cse_acct2"][0]["account"], "uuid-acct2")


if __name__ == "__main__":
    unittest.main()
