"""Tests for unified Live Sessions discovery, tailing, path confinement, and Teamup timestamp truthfulness."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
V2_ROOT = HERE.parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
if str(V2_ROOT) not in sys.path:
    sys.path.insert(0, str(V2_ROOT))

import liveSessionsApi  # noqa: E402
from readers import teamupDecoder  # noqa: E402


class TestLiveSessionsAndTimestamps(unittest.TestCase):
    def test_discovery_merges_claude_codex_antigravity_and_terminal_panes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            claude_dir = root / ".claude" / "projects" / "demo"
            claude_dir.mkdir(parents=True)
            claude_file = claude_dir / "sess-claude-1.jsonl"
            claude_file.write_text(
                "\n".join(
                    [
                        json.dumps(
                            {
                                "timestamp": "2026-12-13T07:00:01.000Z",
                                "type": "user",
                                "sessionId": "sess-claude-1",
                                "cwd": "/Users/example/projects/active/demo",
                                "message": {"content": "Fix the live follow toggle"},
                            }
                        ),
                        json.dumps(
                            {
                                "timestamp": "2026-12-13T07:00:05.000Z",
                                "type": "assistant",
                                "sessionId": "sess-claude-1",
                                "message": {
                                    "model": "claude-fable-5-2",
                                    "content": [
                                        {"type": "thinking", "thinking": "Checking renderWindow", "signature": "sig123"},
                                        {"type": "text", "text": "Updating follow lock."},
                                    ],
                                },
                            }
                        ),
                    ]
                )
                + "\n",
                encoding="utf-8",
            )

            codex_dir = root / ".codex" / "sessions" / "2026" / "12" / "13"
            codex_dir.mkdir(parents=True)
            codex_file = codex_dir / "rollout-2026-12-13T07-00-00-01a26f00-1111-2222-3333-444455556666.jsonl"
            codex_file.write_text(
                "\n".join(
                    [
                        json.dumps(
                            {
                                "timestamp": "2026-12-13T07:00:02.000Z",
                                "type": "session_meta",
                                "payload": {"id": "01a26f00-1111-2222-3333-444455556666", "cwd": "/Users/example/projects/active/demo"},
                            }
                        ),
                        json.dumps(
                            {
                                "timestamp": "2026-12-13T07:00:03.000Z",
                                "type": "turn_context",
                                "payload": {"model": "gpt-6.3-astra"},
                            }
                        ),
                        json.dumps(
                            {
                                "timestamp": "2026-12-13T07:00:06.000Z",
                                "type": "response_item",
                                "payload": {
                                    "type": "reasoning",
                                    "summary": [{"text": "Inspecting tests"}],
                                    "encrypted_content": "gAAAAAB_blob",
                                },
                            }
                        ),
                    ]
                )
                + "\n",
                encoding="utf-8",
            )

            agy_dir = root / ".gemini" / "antigravity-cli" / "brain" / "agy-conv-9" / ".system_generated" / "logs"
            agy_dir.mkdir(parents=True)
            agy_file = agy_dir / "transcript.jsonl"
            agy_file.write_text(
                "\n".join(
                    [
                        json.dumps({"timestamp": "2026-12-13T07:00:04.000Z", "type": "user_input", "text": "Explore hidden reasoning"}),
                        json.dumps({"timestamp": "2026-12-13T07:00:08.000Z", "type": "planner_response", "thinking": "Inspecting DuckDB", "response": "Running query"}),
                    ]
                )
                + "\n",
                encoding="utf-8",
            )

            term_disc = {
                "adapters": [{"id": "herdr", "name": "Herdr", "installed": True, "canPopOut": True}],
                "panes": [
                    {
                        "adapter": "herdr",
                        "paneId": "w1:p1",
                        "title": "Codex demo",
                        "cwd": "/Users/example/projects/active/demo",
                        "agent": "codex",
                        "agentState": "busy",
                        "providerSessionId": "01a26f00-1111-2222-3333-444455556666",
                        "focused": True,
                    }
                ],
            }

            res = liveSessionsApi.list_live_sessions(
                window_minutes=60,
                terminal_discovery=term_disc,
                claude_dir=root / ".claude" / "projects",
                codex_dir=root / ".codex" / "sessions",
                antigravity_dir=root / ".gemini" / "antigravity-cli" / "brain",
            )
            self.assertTrue(res["ok"])
            self.assertEqual(res["total"], 3)
            by_prod = {s["product"]: s for s in res["sessions"]}
            self.assertIn("claudeCode", by_prod)
            self.assertIn("codex", by_prod)
            self.assertIn("antigravity", by_prod)
            # Codex session merged with its live Herdr terminal pane
            self.assertIsNotNone(by_prod["codex"]["terminal"])
            self.assertEqual(by_prod["codex"]["terminal"]["paneId"], "w1:p1")
            self.assertEqual(by_prod["codex"]["state"], "live")

            # Tail preserves thinking + opaqueFields verbatim and enforces root confinement
            tail = liveSessionsApi.tail_live_session(
                str(codex_file),
                allowed_roots=(root / ".codex" / "sessions",),
            )
            self.assertTrue(tail["ok"])
            self.assertEqual(len(tail["events"]), 1)
            self.assertEqual(tail["events"][0]["kind"], "thinking")
            self.assertEqual(tail["events"][0]["opaqueFields"][0]["field"], "encrypted_content")

            # Reject path outside allowed roots
            bad = liveSessionsApi.tail_live_session(
                "/etc/hosts",
                allowed_roots=(root / ".codex" / "sessions",),
            )
            self.assertFalse(bad["ok"])
            self.assertEqual(bad["status"], 400)

    def test_teamup_decoder_marks_untimed_events_as_inferred_not_real(self) -> None:
        evs = teamupDecoder.decode_run_event_object(
            {"type": "thread.started", "thread_id": "01a26f00-0000-0000-0000-000000000001"},
            launch_name="20261211-193500-1-codex-test",
            line_no=1,
            provider="codex",
            started_utc="2026-12-11T19:35:00Z",
        )
        self.assertEqual(len(evs), 1)
        self.assertEqual(evs[0]["ts_source"], "inferred_launch_start")

        timed = teamupDecoder.decode_run_event_object(
            {"type": "thread.started", "timestamp": "2026-12-11T19:36:12.400Z", "thread_id": "abc"},
            launch_name="20261211-193500-1-codex-test",
            line_no=2,
            provider="codex",
            started_utc="2026-12-11T19:35:00Z",
        )
        self.assertEqual(timed[0]["ts_source"], "event")
        self.assertTrue(str(timed[0]["ts_utc"]).startswith("2026-12-11T19:36:12"))

    def test_record_transient_draft_enforces_allowlist_and_appends_jsonl(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            allowed_ws = root / "active" / "corpus-warehouse"
            allowed_ws.mkdir(parents=True)
            disallowed_ws = root / "private" / "secrets"
            disallowed_ws.mkdir(parents=True)
            cfg = root / "watcherConfig.json"
            cfg.write_text(json.dumps({"workspace_allowlist": [str(root / "active")]}), encoding="utf-8")
            spool = root / "draftEvents.jsonl"

            ok_res = liveSessionsApi.record_transient_draft(
                workspace_path=str(allowed_ws),
                artifact_key="new_chat_objective",
                content_text="Draft objective before revision",
                spool_path=spool,
                config_path=cfg,
            )
            self.assertTrue(ok_res["ok"])
            self.assertEqual(ok_res["chars"], len("Draft objective before revision"))
            lines = spool.read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(lines), 1)
            rec = json.loads(lines[0])
            self.assertEqual(rec["artifact_key"], "new_chat_objective")
            self.assertEqual(rec["content_text"], "Draft objective before revision")

            bad_res = liveSessionsApi.record_transient_draft(
                workspace_path=str(disallowed_ws),
                artifact_key="new_chat_objective",
                content_text="Should not persist outside allowlist",
                spool_path=spool,
                config_path=cfg,
            )
            self.assertFalse(bad_res["ok"])
            self.assertEqual(bad_res["status"], 403)
            self.assertEqual(len(spool.read_text(encoding="utf-8").splitlines()), 1)

    def test_build_return_digest_aggregates_ready_turns_and_watcher_sqlite(self) -> None:
        import sqlite3

        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "telemetry.sqlite"
            con = sqlite3.connect(str(db))
            con.executescript(
                """
                CREATE TABLE watcher_meta (key TEXT PRIMARY KEY, value TEXT);
                INSERT INTO watcher_meta VALUES ('status', 'running'), ('last_heartbeat_utc', '2026-12-13T08:00:00Z');
                CREATE TABLE focus_intervals (
                  id INTEGER PRIMARY KEY,
                  duration_ms INTEGER,
                  terminal_pane_id TEXT,
                  terminal_agent TEXT,
                  terminal_cwd TEXT
                );
                INSERT INTO focus_intervals VALUES (1, 180000, 'w18:p1W', 'codex', '/Users/example/projects/active/corpus-warehouse');
                CREATE TABLE idle_intervals (id INTEGER PRIMARY KEY);
                CREATE TABLE voice_events (id INTEGER PRIMARY KEY, audio_seconds REAL, status TEXT);
                INSERT INTO voice_events VALUES (1, 4.2, 'ok'), (2, NULL, 'empty_recording');
                CREATE TABLE shell_events (
                  id INTEGER PRIMARY KEY,
                  ts_utc TEXT,
                  cwd TEXT,
                  git_branch TEXT,
                  exit_code INTEGER,
                  duration_ms INTEGER,
                  command_redacted TEXT
                );
                INSERT INTO shell_events VALUES (1, '2026-12-13T07:59:00Z', '/Users/example/projects/active/corpus-warehouse', 'main', 1, 900, 'pytest -q');
                CREATE TABLE transient_drafts (id INTEGER PRIMARY KEY);
                INSERT INTO transient_drafts VALUES (1);
                CREATE TABLE rig_transitions (id INTEGER PRIMARY KEY);
                """
            )
            con.commit()
            con.close()

            sessions_payload = {
                "sessions": [
                    {
                        "id": "codex:abc",
                        "provider": "codex",
                        "product": "codex",
                        "sessionId": "abc",
                        "label": "Codex ready turn",
                        "model": "gpt-6.3-astra",
                        "state": "recent",
                        "ageSec": 45.0,
                        "lastKind": "message",
                        "lastPreview": "Ready for review.",
                        "terminal": None,
                        "teamupRootId": None,
                    },
                    {
                        "id": "claude:busy",
                        "provider": "claude",
                        "product": "claudeCode",
                        "sessionId": "def",
                        "label": "Claude running tool",
                        "model": "claude-fable-5-2",
                        "state": "live",
                        "ageSec": 3.0,
                        "lastKind": "tool_call",
                        "lastPreview": "Running tests...",
                        "terminal": {"agentState": "busy"},
                        "teamupRootId": None,
                    },
                ]
            }

            digest = liveSessionsApi.build_return_digest(
                sessions_payload=sessions_payload,
                telemetry_db=db,
                camera_safe=False,
            )
            self.assertTrue(digest["ok"])
            self.assertEqual(digest["readyCount"], 1)
            self.assertEqual(digest["readyTurns"][0]["id"], "codex:abc")
            self.assertTrue(digest["watcher"]["available"])
            self.assertEqual(digest["watcher"]["counts"]["voiceEmptyDrops"], 1)
            self.assertEqual(digest["watcher"]["counts"]["shellFailures"], 1)
            self.assertEqual(digest["watcher"]["counts"]["transientDrafts"], 1)
            self.assertEqual(digest["watcher"]["attributedPanes"][0]["paneId"], "w18:p1W")
            self.assertAlmostEqual(digest["watcher"]["attributedPanes"][0]["minutes"], 3.0, places=1)
            self.assertEqual(digest["watcher"]["recentShellFailures"][0]["exitCode"], 1)

    def test_send_live_session_prompt_and_shell_filter(self) -> None:
        calls: list[list[str]] = []

        def fake_runner(argv: list[str], _timeout: float) -> tuple[int, str, str]:
            calls.append(argv)
            if "blocked" in argv[-1]:
                return 1, '{"error":{"message":"agent_blocked"}}', ""
            return 0, '{"ok":true}', ""

        ok = liveSessionsApi.send_live_session_prompt(
            adapter="herdr",
            pane_id="w18:p22",
            text="Run unit tests",
            cmd_runner=fake_runner,
            herdr_bin="/usr/local/bin/herdr",
        )
        self.assertTrue(ok["ok"])
        self.assertEqual(calls[0], ["/usr/local/bin/herdr", "agent", "prompt", "--", "w18:p22", "Run unit tests"])

        blocked = liveSessionsApi.send_live_session_prompt(
            adapter="herdr",
            pane_id="w18:p22",
            text="this is blocked",
            cmd_runner=fake_runner,
            herdr_bin="/usr/local/bin/herdr",
        )
        self.assertFalse(blocked["ok"])
        self.assertEqual(blocked["status"], 409)

        bad_pane = liveSessionsApi.send_live_session_prompt(
            adapter="herdr",
            pane_id="w18;rm -rf /",
            text="hi",
            cmd_runner=fake_runner,
            herdr_bin="/usr/local/bin/herdr",
        )
        self.assertFalse(bad_pane["ok"])
        self.assertEqual(bad_pane["status"], 400)

        wt = liveSessionsApi.send_live_session_prompt(
            adapter="wezterm",
            pane_id="12",
            text="status",
            cmd_runner=fake_runner,
            wezterm_bin="/opt/homebrew/bin/wezterm",
        )
        self.assertTrue(wt["ok"])
        self.assertEqual(
            calls[-1],
            ["/opt/homebrew/bin/wezterm", "cli", "send-text", "--pane-id", "12", "--no-paste", "--", "status\r"],
        )

        # Generic non-agent shell panes should NOT pollute live AI sessions list
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            res = liveSessionsApi.list_live_sessions(
                window_minutes=60,
                terminal_discovery={
                    "adapters": [{"id": "wezterm", "name": "WezTerm", "installed": True}],
                    "panes": [
                        {"adapter": "wezterm", "paneId": "1", "title": "zsh", "cwd": str(root), "agent": None, "focused": True}
                    ],
                },
                claude_dir=root / "c",
                codex_dir=root / "o",
                antigravity_dir=root / "a",
            )
            self.assertEqual(res["total"], 0)

    def test_start_live_chat_dispatches_single_model_to_herdr_not_teamup(self) -> None:
        calls: list[list[str]] = []

        def fake_runner(argv: list[str], _timeout: float) -> tuple[int, str, str]:
            calls.append(argv)
            if argv[1:3] == ["tab", "create"]:
                return 0, '{"result":{"pane_id":"w18:p99"}}', ""
            return 0, '{"ok":true}', ""

        res = liveSessionsApi.start_live_chat(
            provider="codex",
            objective="Check tests",
            repo_path=str(Path.home()),
            model="gpt-6.3-astra",
            effort="persistent",
            fast_mode=False,
            cmd_runner=fake_runner,
            herdr_bin="/usr/local/bin/herdr",
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["mode"], "standard_chat")
        self.assertEqual(res["paneId"], "w18:p99")
        self.assertEqual(calls[0][:4], ["/usr/local/bin/herdr", "tab", "create", "--cwd"])
        self.assertIn("codex", calls[1])
        self.assertIn("-m", calls[1])
        self.assertIn("gpt-6.3-astra", calls[1])
        self.assertIn("model_reasoning_effort=persistent", calls[1])
        self.assertIn('service_tier="default"', calls[1])
        self.assertEqual(calls[2], ["/usr/local/bin/herdr", "agent", "prompt", "--", "w18:p99", "Check tests"])

        # Control characters (\x1b, \x03) in objective must be rejected with 400
        for bad_obj in ("hi\x1b[31m", "abort\x03now"):
            r_ctrl = liveSessionsApi.start_live_chat(
                provider="codex",
                objective=bad_obj,
                repo_path=str(Path.home()),
                cmd_runner=fake_runner,
                herdr_bin="/usr/local/bin/herdr",
            )
            self.assertFalse(r_ctrl["ok"])
            self.assertEqual(r_ctrl["status"], 400)

        # Codex Max + Fast Mode ON passes priority service_tier independently of reasoning effort
        calls.clear()
        res_fast = liveSessionsApi.start_live_chat(
            provider="codex",
            objective="Ship fast",
            repo_path=str(Path.home()),
            model="gpt-6.3-astra",
            effort="max",
            fast_mode=True,
            cmd_runner=fake_runner,
            herdr_bin="/usr/local/bin/herdr",
        )
        self.assertTrue(res_fast["ok"])
        self.assertIn("model_reasoning_effort=max", calls[1])
        self.assertIn('service_tier="priority"', calls[1])

        # Hermes solo standard chat launches directly via Herdr --kind hermes with -m and --reasoning
        calls.clear()
        res_hermes = liveSessionsApi.start_live_chat(
            provider="hermes",
            objective="Check Slack",
            repo_path=str(Path.home()),
            model="claude-fable-5-2",
            effort="high",
            cmd_runner=fake_runner,
            herdr_bin="/usr/local/bin/herdr",
        )
        self.assertTrue(res_hermes["ok"])
        self.assertEqual(res_hermes["kind"], "hermes")
        self.assertIn("--kind", calls[1])
        self.assertIn("hermes", calls[1])
        self.assertIn("-m", calls[1])
        self.assertIn("claude-fable-5-2", calls[1])
        self.assertIn("--reasoning", calls[1])
        self.assertIn("high", calls[1])

        # Reject outside home directory
        bad = liveSessionsApi.start_live_chat(
            provider="claude",
            objective="Hi",
            repo_path="/etc",
            cmd_runner=fake_runner,
            herdr_bin="/usr/local/bin/herdr",
        )
        self.assertFalse(bad["ok"])
        self.assertEqual(bad["status"], 403)

    def test_stream_reconnect_mid_batch_delivers_all_events_and_retains_partial_jsonl_lines(self) -> None:
        import threading

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cdir = root / ".claude" / "projects" / "demo"
            cdir.mkdir(parents=True)
            fpath = cdir / "sess-reconnect.jsonl"

            def mk_claude_line(idx: int, txt: str, thinking: str | None = None) -> str:
                blocks = []
                if thinking:
                    blocks.append({"type": "thinking", "thinking": thinking, "signature": f"sig_{idx}"})
                blocks.append({"type": "text", "text": txt})
                return json.dumps({
                    "timestamp": f"2026-12-13T19:00:0{idx}.000Z",
                    "type": "assistant",
                    "sessionId": "sess-reconnect",
                    "message": {"model": "claude-fable-5-2", "content": blocks},
                })

            # Start with 1 baseline line
            fpath.write_text(mk_claude_line(1, "baseline") + "\n", encoding="utf-8")
            snap = liveSessionsApi.tail_live_session(str(fpath), allowed_roots=(cdir,))
            self.assertEqual(snap["nextLine"], 1)

            # Append a 4-event batch (line 2 has 2 blocks: thinking + text; lines 3 and 4 have 1 block each)
            with fpath.open("a", encoding="utf-8") as fh:
                fh.write(mk_claude_line(2, "msg2", thinking="think2") + "\n")
                fh.write(mk_claude_line(3, "msg3") + "\n")
                fh.write(mk_claude_line(4, "msg4") + "\n")

            # Disconnect immediately after receiving event 1 of the 4-event batch (max_events=1)
            chunks1 = list(
                liveSessionsApi.iter_live_session_stream(
                    str(fpath),
                    since_line=1,
                    poll_interval_s=0.05,
                    max_events=1,
                    allowed_roots=(cdir,),
                )
            )
            self.assertEqual(len(chunks1), 1)
            data_line = [ln for ln in chunks1[0].splitlines() if ln.startswith("data:")][0]
            p1 = json.loads(data_line[5:].strip())
            self.assertEqual(p1["event"]["text"], "think2")
            self.assertIn("cursor", p1)

            # Reconnect using ONLY legacy nextLine (worst case) -> must still deliver msg2, msg3, msg4!
            stop_ev = threading.Event()
            chunks_legacy = list(
                liveSessionsApi.iter_live_session_stream(
                    str(fpath),
                    since_line=p1["nextLine"],
                    poll_interval_s=0.05,
                    max_events=4,
                    stop_event=stop_ev,
                    allowed_roots=(cdir,),
                )
            )
            legacy_texts = [
                json.loads([ln for ln in c.splitlines() if ln.startswith("data:")][0][5:].strip())["event"]["text"]
                for c in chunks_legacy
            ]
            for expected in ("msg2", "msg3", "msg4"):
                self.assertIn(expected, legacy_texts)

            # Reconnect using exact cursor -> must deliver ONLY the 3 remaining events with zero duplicates!
            chunks_exact = list(
                liveSessionsApi.iter_live_session_stream(
                    str(fpath),
                    since_cursor=p1["cursor"],
                    poll_interval_s=0.05,
                    max_events=3,
                    allowed_roots=(cdir,),
                )
            )
            exact_texts = [
                json.loads([ln for ln in c.splitlines() if ln.startswith("data:")][0][5:].strip())["event"]["text"]
                for c in chunks_exact
            ]
            self.assertEqual(exact_texts, ["msg2", "msg3", "msg4"])

            # Partial trailing JSONL write: must NOT advance nextLine past incomplete line 5!
            full_line5 = mk_claude_line(5, "completed-after-partial")
            half1, half2 = full_line5[: len(full_line5) // 2], full_line5[len(full_line5) // 2 :] + "\n"
            with fpath.open("a", encoding="utf-8") as fh:
                fh.write(half1)
            partial_tail = liveSessionsApi.tail_live_session(str(fpath), since_line=4, allowed_roots=(cdir,))
            self.assertEqual(partial_tail["events"], [])
            self.assertEqual(partial_tail["nextLine"], 4)

            # Finish writing line 5 -> next poll delivers it cleanly!
            with fpath.open("a", encoding="utf-8") as fh:
                fh.write(half2)
            done_tail = liveSessionsApi.tail_live_session(str(fpath), since_line=partial_tail["nextLine"], allowed_roots=(cdir,))
            self.assertEqual([e["text"] for e in done_tail["events"]], ["completed-after-partial"])
            self.assertEqual(done_tail["nextLine"], 5)

            # File truncation / replacement emits explicit `event: reset`
            fpath.write_text(mk_claude_line(1, "after-reset") + "\n", encoding="utf-8")
            reset_chunks = list(
                liveSessionsApi.iter_live_session_stream(
                    str(fpath),
                    since_line=5,
                    poll_interval_s=0.05,
                    max_events=1,
                    allowed_roots=(cdir,),
                )
            )
            self.assertEqual(len(reset_chunks), 1)
            self.assertIn("event: reset", reset_chunks[0])
            self.assertIn("after-reset", reset_chunks[0])


class TestHerdrAvailability(unittest.TestCase):
    """is_herdr_available() reports the optional Herdr CLI without running it."""

    def _make_binary(self, tmp: str, *, executable: bool) -> Path:
        path = Path(tmp) / "herdr"
        path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        path.chmod(0o755 if executable else 0o644)
        return path

    def test_absent_when_herdr_is_not_on_path_or_in_install_dirs(self) -> None:
        with mock.patch.object(liveSessionsApi, "_resolve_cli_binary", return_value=None) as resolver:
            self.assertIs(liveSessionsApi.is_herdr_available(), False)
        resolver.assert_called_once()
        self.assertEqual(resolver.call_args.args[0], "herdr")

    def test_present_when_herdr_is_on_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            binary = self._make_binary(tmp, executable=True)
            with mock.patch.object(liveSessionsApi.shutil, "which", return_value=str(binary)) as which:
                self.assertIs(liveSessionsApi.is_herdr_available(), True)
            which.assert_called_once_with("herdr")

    def test_explicit_binary_counts_only_when_it_is_an_executable_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            binary = self._make_binary(tmp, executable=True)
            self.assertIs(liveSessionsApi.is_herdr_available(herdr_bin=str(binary)), True)
            binary.chmod(0o644)
            self.assertIs(liveSessionsApi.is_herdr_available(herdr_bin=str(binary)), False)
            self.assertIs(liveSessionsApi.is_herdr_available(herdr_bin=str(Path(tmp) / "missing")), False)
            self.assertIs(liveSessionsApi.is_herdr_available(herdr_bin=tmp), False)

    def test_launch_still_refuses_with_503_when_herdr_is_absent(self) -> None:
        with mock.patch.object(liveSessionsApi, "_resolve_cli_binary", return_value=None):
            self.assertIs(liveSessionsApi.is_herdr_available(), False)
            res = liveSessionsApi.start_live_chat(provider="claude", objective="hello")
        self.assertEqual(res["status"], 503, res)
        self.assertFalse(res["ok"])


if __name__ == "__main__":
    unittest.main()
