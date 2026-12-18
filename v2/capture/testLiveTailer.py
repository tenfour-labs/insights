"""Unit and integration tests for Tier 3/4 LiveRunTailer."""

from __future__ import annotations

import hashlib
import http.client
import json
import os
import sqlite3
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import zstandard as zstd

V2_DIR = Path(__file__).resolve().parent.parent
if str(V2_DIR) not in sys.path:
    sys.path.insert(0, str(V2_DIR))

from capture.liveTailer import LiveRunTailer  # noqa: E402
from capture.passthroughLogger import LocalPassthroughLogger  # noqa: E402


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _init_test_board_db(db_path: Path) -> None:
    con = sqlite3.connect(str(db_path))
    try:
        con.execute("PRAGMA journal_mode=WAL")
        con.executescript(
            """
            CREATE TABLE messages (
                id INTEGER PRIMARY KEY,
                ts TEXT NOT NULL,
                sender TEXT NOT NULL,
                recipient TEXT NOT NULL,
                thread TEXT NOT NULL,
                kind TEXT NOT NULL,
                body TEXT NOT NULL,
                refs TEXT NOT NULL DEFAULT '[]',
                reply_to INTEGER,
                status TEXT NOT NULL DEFAULT 'open'
            );
            CREATE TABLE findings (
                id INTEGER PRIMARY KEY,
                thread TEXT NOT NULL,
                key TEXT NOT NULL,
                severity TEXT NOT NULL,
                location TEXT NOT NULL DEFAULT '',
                body TEXT NOT NULL,
                reporter TEXT NOT NULL,
                round INTEGER NOT NULL DEFAULT 0,
                state TEXT NOT NULL,
                fixer TEXT,
                commit_sha TEXT,
                proof TEXT,
                reason TEXT,
                check_output TEXT,
                proof_cwd TEXT,
                revision INTEGER NOT NULL DEFAULT 0,
                created_ts TEXT NOT NULL,
                updated_ts TEXT NOT NULL
            );
            CREATE TABLE trace_anchors (
                anchor_id TEXT PRIMARY KEY,
                message_id INTEGER,
                launch_id TEXT,
                provider TEXT,
                provider_session_id TEXT,
                event_seq INTEGER,
                byte_offset INTEGER,
                raw_locator TEXT,
                quoted_excerpt TEXT,
                created_at TEXT NOT NULL
            );
            CREATE TABLE team_participants (
                participant_id TEXT PRIMARY KEY,
                run_id TEXT,
                provider TEXT,
                role TEXT,
                requested_model TEXT,
                observed_model TEXT,
                effort TEXT,
                access_mode TEXT,
                worktree_name TEXT,
                status TEXT,
                launch_id TEXT,
                provider_session_id TEXT,
                updated_at TEXT NOT NULL
            );
            """
        )
        con.commit()
    finally:
        con.close()


class LiveRunTailerTest(unittest.TestCase):
    def test_split_multibyte_utf8_partial_lines_and_opaque_blob_parity(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            teamup_dir = Path(tmp) / ".teamup"
            launch_dir = teamup_dir / "runs" / "20261212-100000-001-codex-test"
            launch_dir.mkdir(parents=True)
            events_path = launch_dir / "events.jsonl"

            raw_encrypted = "gAAAAABnTailerVerbatim_" + ("abcdef0123456789" * 16) + "=="
            raw_sig = "EqoBCkYIAxgC_TailerSig_" + ("9876543210fedcba" * 10) + "=="
            utf8_text = "Reasoning check: Ω ≈ π 🚀 multi-byte UTF-8 boundary intact."

            line1_bytes = (
                json.dumps(
                    {
                        "type": "item.completed",
                        "timestamp": "2026-12-12T10:00:01Z",
                        "item": {
                            "id": "rs_01",
                            "type": "reasoning",
                            "text": utf8_text,
                            "encrypted_content": raw_encrypted,
                        },
                    },
                    ensure_ascii=False,
                    separators=(",", ":"),
                )
                + "\n"
            ).encode("utf-8")

            line2_bytes = (
                json.dumps(
                    {
                        "type": "assistant",
                        "timestamp": "2026-12-12T10:00:02Z",
                        "message": {
                            "id": "msg_tail_01",
                            "content": [
                                {"type": "thinking", "thinking": "Signed step", "signature": raw_sig},
                                {"type": "redacted_thinking", "data": "Cm0KRedactedTailerVerbatim=="},
                            ],
                        },
                    },
                    ensure_ascii=False,
                    separators=(",", ":"),
                )
                + "\n"
            ).encode("utf-8")

            # Find exact byte index inside the 4-byte emoji 🚀 (\xf0\x9f\x9a\x80) to split right in the middle!
            rocket_idx = line1_bytes.index("🚀".encode("utf-8"))
            split_point = rocket_idx + 2  # Split 4-byte UTF-8 character across two disk writes

            tailer = LiveRunTailer(teamup_dir)

            # Write first half (mid-UTF-8, no trailing newline)
            events_path.write_bytes(line1_bytes[:split_point])
            ev_part1 = tailer.poll()
            self.assertEqual(ev_part1, [])
            snap1 = tailer.snapshot_state(poll_first=False)
            tracked = next(iter(snap1["trackedFiles"].values()))
            self.assertEqual(tracked["pendingBytes"], split_point)

            # Write remaining bytes of line 1 + first 25 bytes of line 2 (another partial trailing line)
            with events_path.open("ab") as fh:
                fh.write(line1_bytes[split_point:] + line2_bytes[:25])
            ev_part2 = tailer.poll()
            self.assertEqual(len(ev_part2), 1)
            self.assertEqual(ev_part2[0]["text"], utf8_text)
            self.assertNotIn("\ufffd", ev_part2[0]["text"])
            self.assertEqual(ev_part2[0]["byte_offset"], 0)
            self.assertEqual(len(ev_part2[0]["opaque_blobs"]), 1)
            self.assertEqual(ev_part2[0]["opaque_blobs"][0]["value"], raw_encrypted)
            self.assertEqual(ev_part2[0]["opaque_blobs"][0]["sha256"], _sha256_text(raw_encrypted))

            # Finish writing line 2 (2 canonical content blocks: thinking + redacted_thinking)
            with events_path.open("ab") as fh:
                fh.write(line2_bytes[25:])
            ev_part3 = tailer.poll()
            self.assertEqual(len(ev_part3), 2)
            self.assertEqual(ev_part3[0]["byte_offset"], len(line1_bytes))
            self.assertEqual(ev_part3[1]["byte_offset"], len(line1_bytes))
            blobs2 = {b["field"]: b for ev in ev_part3 for b in ev["opaque_blobs"]}
            self.assertEqual(blobs2["signature"]["value"], raw_sig)
            self.assertEqual(blobs2["signature"]["sha256"], _sha256_text(raw_sig))
            self.assertEqual(blobs2["data"]["value"], "Cm0KRedactedTailerVerbatim==")

            parity = tailer.verify_archive_parity()
            self.assertTrue(parity["ok"], parity)
            self.assertTrue(parity["exactMatch"])
            self.assertTrue(parity["opaqueBlobHashParity"])
            self.assertEqual(parity["liveOpaqueBlobCount"], 3)
            self.assertEqual(parity["archiveOpaqueBlobCount"], 3)
            self.assertEqual(parity["pendingPartialFiles"], [])

    def test_file_truncation_and_inode_rotation_recover_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            teamup_dir = Path(tmp) / ".teamup"
            launch_dir = teamup_dir / "runs" / "20261212-101000-002-claude-rotate"
            launch_dir.mkdir(parents=True)
            events_path = launch_dir / "events.jsonl"

            tailer = LiveRunTailer(teamup_dir)

            # Generation 0: 2 lines
            events_path.write_text(
                json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "gen0-line1"}}) + "\n"
                + json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "gen0-line2"}}) + "\n",
                encoding="utf-8",
            )
            gen0 = tailer.poll()
            self.assertEqual(len(gen0), 2)
            self.assertEqual([e["text"] for e in gen0], ["gen0-line1", "gen0-line2"])

            # Generation 1: Atomic replacement (new inode!)
            replacement = launch_dir / "events.jsonl.new"
            replacement.write_text(
                json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "gen1-replaced"}}) + "\n",
                encoding="utf-8",
            )
            os.replace(replacement, events_path)
            gen1 = tailer.poll()
            self.assertEqual(len(gen1), 1)
            self.assertEqual(gen1[0]["text"], "gen1-replaced")
            self.assertEqual(gen1[0]["generation"], 1)

            # Generation 2: In-place truncation (shorter content, same inode)
            with events_path.open("wb") as fh:
                fh.write(b'{"type":"result","result":"short"}\n')
            gen2 = tailer.poll()
            self.assertEqual(len(gen2), 1)
            self.assertEqual(gen2[0]["text"], "short")
            self.assertEqual(gen2[0]["generation"], 2)

            # Cursor sequence remains strictly monotonic across rotations
            all_evs = tailer.events_since(0, poll_first=False)
            self.assertEqual([e["cursor_seq"] for e in all_evs], [1, 2, 3, 4])

            parity = tailer.verify_archive_parity()
            self.assertTrue(parity["ok"], parity)
            self.assertEqual(parity["rotationsDetected"], 2)
            self.assertEqual(parity["liveLineEventCount"], 1)
            self.assertEqual(parity["archiveLineEventCount"], 1)

    def test_board_sqlite_online_backup_and_disconnect_reopen_cursor_parity(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo_root = Path(tmp) / "repo"
            teamup_dir = repo_root / ".teamup"
            runs_dir = teamup_dir / "runs" / "20261212-102000-003-codex-live"
            runs_dir.mkdir(parents=True)
            board_path = teamup_dir / "board.sqlite"
            _init_test_board_db(board_path)

            # Also verify auto-detection of repo_root -> repo_root/.teamup
            tailer = LiveRunTailer(repo_root)
            self.assertEqual(tailer.teamup_dir, teamup_dir.resolve())

            # Keep a live WAL writer connection open throughout the test to prove zero lock contention!
            writer = sqlite3.connect(str(board_path), timeout=5.0)
            writer.execute("PRAGMA journal_mode=WAL")
            try:
                # Wave 1: 1 run event + 1 board message + 1 finding + 1 participant
                events_file = runs_dir / "events.jsonl"
                with events_file.open("ab") as fh:
                    fh.write(
                        (
                            json.dumps(
                                {
                                    "type": "item.completed",
                                    "item": {
                                        "type": "reasoning",
                                        "text": "Wave 1 reasoning",
                                        "encrypted_content": "gAAAAABnWave1Blob001==",
                                    },
                                }
                            )
                            + "\n"
                        ).encode("utf-8")
                    )

                writer.execute(
                    "INSERT INTO messages (id, ts, sender, recipient, thread, kind, body, refs, status) "
                    "VALUES (1, '2026-12-12T10:20:01Z', 'codex', 'claude', 't1', 'claim', 'Checked WAL backup.', '[]', 'open')"
                )
                writer.execute(
                    "INSERT INTO findings (id, thread, key, severity, location, body, reporter, round, state, proof, revision, created_ts, updated_ts) "
                    "VALUES (1, 't1', 'f-wal', 'P1', 'liveTailer.py:1', 'Verify online backup', 'codex', 1, 'open', 'echo never-run', 0, '2026-12-12T10:20:01Z', '2026-12-12T10:20:01Z')"
                )
                writer.execute(
                    "INSERT INTO team_participants (participant_id, run_id, provider, role, requested_model, status, updated_at) "
                    "VALUES ('p-codex', 'run-1', 'codex', 'reviewer', 'gpt-6.3-astra', 'running', '2026-12-12T10:20:01Z')"
                )
                writer.commit()

                # Client reads wave 1 and records high-water cursor before disconnecting
                wave1 = tailer.events_since(0)
                self.assertEqual(len(wave1), 4)
                cursor_before_disconnect = wave1[-1]["cursor_seq"]

                # Verify finding proof is strictly inspect_only
                finding_ev = next(e for e in wave1 if e["event_type"] == "board_finding")
                self.assertEqual(finding_ev["payload"]["proof_mode"], "inspect_only")
                self.assertFalse(finding_ev["payload"]["proof_executable"])

                # Wave 2 while client is disconnected: WAL-only writes + new run event + pinned trace anchor
                with events_file.open("ab") as fh:
                    fh.write(
                        (
                            json.dumps(
                                {
                                    "type": "item.completed",
                                    "item": {"type": "agent_message", "text": "Wave 2 answer"},
                                }
                            )
                            + "\n"
                        ).encode("utf-8")
                    )
                writer.execute(
                    "INSERT INTO messages (id, ts, sender, recipient, thread, kind, body, refs, status) "
                    "VALUES (2, '2026-12-12T10:20:05Z', 'claude', 'codex', 't1', 'result', 'Pinned reasoning excerpt.', '[]', 'closed')"
                )
                writer.execute(
                    "INSERT INTO trace_anchors (anchor_id, message_id, launch_id, provider, event_seq, byte_offset, raw_locator, quoted_excerpt, created_at) "
                    "VALUES ('anc-01', 2, '20261212-102000-003-codex-live', 'codex', 1, 0, 'events.jsonl#L1', 'Wave 1 reasoning', '2026-12-12T10:20:05Z')"
                )
                writer.execute(
                    "UPDATE findings SET state='verified', revision=1, updated_ts='2026-12-12T10:20:06Z' WHERE id=1"
                )
                writer.commit()

                # Client reconnects and resumes strictly from cursor_before_disconnect
                resumed = tailer.events_since(cursor_before_disconnect)
                self.assertEqual(len(resumed), 4)
                resumed_types = [e["event_type"] for e in resumed]
                self.assertIn("trace_event", resumed_types)
                self.assertIn("board_message", resumed_types)
                self.assertIn("anchor_pinned", resumed_types)
                self.assertIn("board_finding", resumed_types)

                # Zero missing and zero duplicated cursor_seq across disconnect/reopen
                combined = wave1 + resumed
                self.assertEqual([e["cursor_seq"] for e in combined], list(range(1, len(combined) + 1)))
                self.assertEqual(len(combined), len(tailer.events_since(0, poll_first=False)))

                # Verify online backup counter incremented and exact archive parity matches 1-to-1
                snap = tailer.snapshot_state(poll_first=False)
                self.assertGreaterEqual(snap["board"]["backupsCompleted"], 2)
                self.assertEqual(snap["board"]["messagesCount"], 2)
                self.assertEqual(snap["board"]["traceAnchorsCount"], 1)

                parity = tailer.verify_archive_parity()
                self.assertTrue(parity["ok"], parity)
                self.assertTrue(parity["exactMatch"])
                self.assertTrue(parity["opaqueBlobHashParity"])
                self.assertTrue(parity["boardParity"]["ok"])
                self.assertEqual(parity["boardParity"]["liveMessages"], 2)
                self.assertEqual(parity["boardParity"]["liveAnchors"], 1)
            finally:
                writer.close()

    def test_zst_archive_and_tier1_passthrough_journal_end_to_end_parity(self) -> None:
        class _MiniUpstreamHandler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:
                return

            def do_POST(self) -> None:
                cl = int(self.headers.get("Content-Length") or "0")
                if cl:
                    self.rfile.read(cl)
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                frame = (
                    'event: response.output_item.done\n'
                    'data: {"type":"response.output_item.done","item":{"id":"rs_e2e","type":"reasoning",'
                    '"encrypted_content":"gAAAAABnEndToEndVerbatimOpaqueBlob777=="}}\n\n'
                ).encode("utf-8")
                self.wfile.write(f"{len(frame):x}\r\n".encode("ascii") + frame + b"\r\n0\r\n\r\n")
                self.wfile.flush()

        mock_srv = ThreadingHTTPServer(("127.0.0.1", 0), _MiniUpstreamHandler)
        mock_srv.daemon_threads = True
        mock_port = int(mock_srv.server_address[1])
        t = threading.Thread(target=mock_srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        t.start()

        try:
            with tempfile.TemporaryDirectory() as tmp:
                teamup_dir = Path(tmp) / ".teamup"
                zst_run_dir = teamup_dir / "runs" / "20261212-103000-004-claude-zst"
                zst_run_dir.mkdir(parents=True)
                jdir = teamup_dir / "passthrough"
                jdir.mkdir(parents=True)

                # Write compressed .jsonl.zst run archive
                raw_zst_lines = (
                    json.dumps(
                        {
                            "type": "assistant",
                            "message": {
                                "id": "msg_zst_1",
                                "content": [
                                    {
                                        "type": "thinking",
                                        "thinking": "Compressed trace step",
                                        "signature": "EqoBCkYIAxgC_ZstSignature==",
                                    }
                                ],
                            },
                        }
                    )
                    + "\n"
                ).encode("utf-8")
                (zst_run_dir / "events.jsonl.zst").write_bytes(zstd.ZstdCompressor(level=3).compress(raw_zst_lines))

                # Drive real Tier 1 LocalPassthroughLogger into teamup_dir/passthrough
                logger = LocalPassthroughLogger(
                    host="127.0.0.1",
                    port=0,
                    journal_dir=jdir,
                    upstream_overrides={"openai": f"http://127.0.0.1:{mock_port}"},
                )
                st = logger.start()
                try:
                    tailer = LiveRunTailer(teamup_dir, journal_dir=jdir)
                    # Initial poll gets zst archive event
                    initial = tailer.events_since(0)
                    self.assertEqual(len(initial), 1)
                    self.assertEqual(initial[0]["text"], "Compressed trace step")

                    # Fire real HTTP pass-through request
                    conn = http.client.HTTPConnection("127.0.0.1", st["port"], timeout=5.0)
                    try:
                        conn.request(
                            "POST",
                            "/openai/v1/responses",
                            body=b'{"model":"gpt-6.3-astra","stream":true}',
                            headers={"Content-Type": "application/json", "X-TF-Run-Id": "run_e2e_01"},
                        )
                        resp = conn.getresponse()
                        resp.read()
                        self.assertEqual(resp.status, 200)
                    finally:
                        conn.close()

                    after = tailer.events_since(initial[-1]["cursor_seq"])
                    journal_evs = [e for e in after if e["source"] == "passthrough_journal"]
                    self.assertGreaterEqual(len(journal_evs), 3)  # request + opaque_blob + response_done
                    blob_vals = [b["value"] for e in journal_evs for b in (e.get("opaque_blobs") or [])]
                    self.assertIn("gAAAAABnEndToEndVerbatimOpaqueBlob777==", blob_vals)

                    parity = tailer.verify_archive_parity()
                    self.assertTrue(parity["ok"], parity)
                    self.assertTrue(parity["exactMatch"])
                    self.assertTrue(parity["opaqueBlobHashParity"])
                    self.assertEqual(parity["liveOpaqueBlobCount"], 2)

                    # Cold reopen: fresh tailer instance matches live tailer 1-to-1 on event IDs & opaque hashes
                    reopened = LiveRunTailer(teamup_dir, journal_dir=jdir)
                    reopened_events = reopened.events_since(0)
                    live_events = tailer.events_since(0, poll_first=False)
                    self.assertEqual(
                        sorted(e["event_id"] for e in reopened_events),
                        sorted(e["event_id"] for e in live_events),
                    )
                    self.assertEqual(
                        sorted(b["sha256"] for e in reopened_events for b in (e.get("opaque_blobs") or [])),
                        sorted(b["sha256"] for e in live_events for b in (e.get("opaque_blobs") or [])),
                    )
                finally:
                    logger.stop()
        finally:
            mock_srv.shutdown()
            mock_srv.server_close()
            t.join(timeout=3.0)

    def test_legacy_v1_readonly_0444_board_sqlite_reads_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            teamup_dir = Path(tmp) / ".teamup"
            teamup_dir.mkdir(parents=True)
            board_path = teamup_dir / "board.sqlite"
            con = sqlite3.connect(str(board_path))
            try:
                con.executescript(
                    """
                    CREATE TABLE messages (
                        id INTEGER PRIMARY KEY, ts TEXT NOT NULL, sender TEXT NOT NULL,
                        recipient TEXT NOT NULL, thread TEXT NOT NULL, kind TEXT NOT NULL,
                        body TEXT NOT NULL, refs TEXT NOT NULL DEFAULT '[]',
                        reply_to INTEGER, status TEXT NOT NULL DEFAULT 'open'
                    );
                    INSERT INTO messages (id, ts, sender, recipient, thread, kind, body)
                    VALUES (1, '2026-12-11T12:00:00Z', 'codex', 'claude', 't1', 'note', 'Legacy v1 board message');
                    """
                )
                con.commit()
            finally:
                con.close()

            os.chmod(board_path, 0o444)
            try:
                tailer = LiveRunTailer(teamup_dir)
                evs = tailer.events_since(0)
                self.assertEqual(len(evs), 1)
                self.assertEqual(evs[0]["event_type"], "board_message")
                self.assertEqual(evs[0]["text"], "Legacy v1 board message")
                parity = tailer.verify_archive_parity()
                self.assertTrue(parity["ok"], parity)
            finally:
                os.chmod(board_path, 0o644)

    def test_first_proof_live_vs_teamup_decoder_exact_parity(self) -> None:
        from readers.teamupDecoder import FIRST_PROOF_ROOT

        if not FIRST_PROOF_ROOT.is_dir():
            self.skipTest("FIRST_PROOF_ROOT not present")
        tailer = LiveRunTailer(FIRST_PROOF_ROOT, include_board=True)
        parity = tailer.verify_archive_parity()
        self.assertTrue(parity["ok"], parity)
        self.assertTrue(parity["exactMatch"])
        dp = parity["decoderParity"]
        self.assertTrue(dp["ok"], dp)
        self.assertGreaterEqual(dp["launchesChecked"], 4)
        self.assertGreaterEqual(dp["liveRunEvents"], 251)
        self.assertEqual(dp["liveRunEvents"], dp["decoderRunEvents"])
        self.assertEqual(dp["missingFromLive"], [])
        self.assertEqual(dp["extraInLive"], [])
        self.assertEqual(dp["classificationDiffs"], [])

    def test_retry_events_nested_journals_and_inplace_rewrite_overlap_detection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            teamup_dir = Path(tmp) / ".teamup"
            launch_name = "20261213-190500-200-codex-retryTail"
            launch_dir = teamup_dir / "runs" / launch_name
            launch_dir.mkdir(parents=True)
            nested_jdir = teamup_dir / "passthrough" / launch_name
            nested_jdir.mkdir(parents=True)
            nested_jfile = nested_jdir / "passthrough.jsonl"
            nested_jfile.write_text(
                json.dumps({"kind": "request", "provider": "openai", "run_id": "r1", "launch_id": launch_name}) + "\n",
                encoding="utf-8",
            )
            (launch_dir / "result.json").write_text(
                json.dumps({"agent": "codex", "state": "done", "passthrough_journal_path": str(nested_jfile)}),
                encoding="utf-8",
            )
            (launch_dir / "events.jsonl").write_text(
                json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "empty-first"}}) + "\n",
                encoding="utf-8",
            )
            (launch_dir / "events-retry.jsonl").write_text(
                json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "retry-final"}}) + "\n",
                encoding="utf-8",
            )

            tailer = LiveRunTailer(teamup_dir, include_board=False)
            evs = tailer.events_since(0)
            texts = [e["text"] for e in evs if e["source"] == "run_events"]
            self.assertEqual(texts, ["empty-first", "retry-final"])
            self.assertEqual(len({e["event_id"] for e in evs if e["source"] == "run_events"}), 2)
            j_evs = [e for e in evs if e["source"] == "passthrough_journal"]
            self.assertEqual(len(j_evs), 1)
            # Exact archive parity with teamupDecoder including events-retry.jsonl
            parity = tailer.verify_archive_parity()
            self.assertTrue(parity["ok"], parity)
            self.assertEqual(parity["decoderParity"]["liveRunEvents"], 2)
            self.assertEqual(parity["decoderParity"]["decoderRunEvents"], 2)
            self.assertEqual(parity["decoderParity"]["missingFromLive"], [])

            # Same-size or longer in-place rewrite must be detected by trailing overlap check!
            ev1_path = launch_dir / "events.jsonl"
            with ev1_path.open("r+b") as fh:
                fh.seek(0)
                fh.write(
                    (json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "REWRITTEN-01-EXTENDED"}}) + "\n").encode("utf-8")
                )
            gen_evs = tailer.poll()
            self.assertTrue(any(e["text"] == "REWRITTEN-01-EXTENDED" and e["generation"] >= 1 for e in gen_evs), gen_evs)


if __name__ == "__main__":
    unittest.main()
