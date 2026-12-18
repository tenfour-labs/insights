"""Unit tests for `v2/build/extractExecutionSignals.py`."""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

import duckdb

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import extractExecutionSignals as sig


class TestExtractExecutionSignals(unittest.TestCase):
    def _make_events_con(self) -> duckdb.DuckDBPyConnection:
        con = duckdb.connect(":memory:")
        con.execute(
            """
            CREATE TABLE events (
                event_id VARCHAR,
                product VARCHAR,
                session_id VARCHAR,
                seq INTEGER,
                native_id VARCHAR,
                parent_native_id VARCHAR,
                ts_utc TIMESTAMPTZ,
                role VARCHAR,
                kind VARCHAR,
                text VARCHAR,
                content_json VARCHAR,
                source_flags VARCHAR,
                cwd VARCHAR
            )
            """
        )
        return con

    def test_codex_thread_turns_never_promotes_commentary_to_final_answer(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            dbp = Path(td) / "codexThreadHistory.sqlite"
            sq = sqlite3.connect(dbp)
            sq.execute(
                """
                CREATE TABLE thread_turns (
                    thread_id TEXT, turn_id TEXT, status TEXT, error_json TEXT,
                    started_at INTEGER, completed_at INTEGER, duration_ms INTEGER,
                    first_user_item_id TEXT, final_agent_item_id TEXT
                )
                """
            )
            sq.execute(
                """
                CREATE TABLE thread_items (
                    thread_id TEXT, turn_id TEXT, item_id TEXT,
                    rollout_ordinal INTEGER, item_type TEXT, item_json TEXT
                )
                """
            )
            # Turn 1: has commentary + true final_answer
            sq.execute(
                "INSERT INTO thread_turns VALUES ('t1', 'u1', 'completed', NULL, 1796000000000, 1796000005000, 5000, 'user_1', 'ans_final')"
            )
            sq.execute(
                "INSERT INTO thread_items VALUES ('t1', 'u1', 'user_1', 1, 'userMessage', ?)",
                (json.dumps({"type": "userMessage", "content": [{"type": "text", "text": "Fix parser"}]}),),
            )
            sq.execute(
                "INSERT INTO thread_items VALUES ('t1', 'u1', 'ans_comm', 2, 'agentMessage', ?)",
                (json.dumps({"type": "agentMessage", "phase": "commentary", "text": "I am checking the file now..."}),),
            )
            sq.execute(
                "INSERT INTO thread_items VALUES ('t1', 'u1', 'ans_final', 3, 'agentMessage', ?)",
                (json.dumps({"type": "agentMessage", "phase": "final_answer", "text": "Fixed and 29/29 tests pass."}),),
            )
            # Turn 2: interrupted turn with ONLY commentary -> must have has_final_answer = False
            sq.execute(
                "INSERT INTO thread_turns VALUES ('t1', 'u2', 'interrupted', NULL, 1796000010000, 1796000012000, 2000, 'user_2', 'comm_only')"
            )
            sq.execute(
                "INSERT INTO thread_items VALUES ('t1', 'u2', 'comm_only', 1, 'agentMessage', ?)",
                (json.dumps({"type": "agentMessage", "phase": "commentary", "text": "Let me inspect..."}),),
            )
            sq.commit()
            sq.close()

            con = self._make_events_con()
            n = sig.build_codex_thread_turns(con, db_paths=[str(dbp)])
            self.assertEqual(n, 2)
            rows = {
                r[0]: r[1:]
                for r in con.execute(
                    "SELECT turn_id, final_agent_text, final_agent_phase, commentary_count, has_final_answer FROM codex_thread_turns"
                ).fetchall()
            }
            self.assertEqual(rows["u1"][0], "Fixed and 29/29 tests pass.")
            self.assertEqual(rows["u1"][1], "final_answer")
            self.assertEqual(rows["u1"][2], 1)
            self.assertTrue(rows["u1"][3])

            self.assertIsNone(rows["u2"][0])
            self.assertFalse(rows["u2"][3])

    def test_code_edits_and_parsed_checks_claude_is_error_and_codex_exit_code(self) -> None:
        con = self._make_events_con()
        ts = datetime(2026, 12, 14, 12, 0, 0, tzinfo=timezone.utc)
        rows = [
            # Claude originalFile edit
            (
                "ev_cc_edit",
                "claudeCode",
                "s1",
                1,
                None,
                None,
                ts,
                "tool",
                "tool_result",
                "Updated foo.py",
                json.dumps(
                    {
                        "toolUseResult": {
                            "type": "update",
                            "filePath": "/repo/foo.py",
                            "originalFile": "x = 1\n",
                            "structuredPatch": [{"oldStart": 1, "lines": ["-x = 1", "+x = 2"]}],
                            "userModified": False,
                        }
                    }
                ),
                json.dumps({"tool": "Edit", "toolUseResult": True}),
                "/repo",
            ),
            # Codex patch_apply_end edit
            (
                "ev_cx_patch",
                "codex",
                "s2",
                1,
                None,
                None,
                ts,
                "tool",
                "tool_result",
                "Applied patch",
                json.dumps(
                    {
                        "type": "patch_apply_end",
                        "success": True,
                        "status": "completed",
                        "changes": {"/repo/bar.py": {"type": "update", "unified_diff": "@@ -1 +1 @@\n-a\n+b\n"}},
                    }
                ),
                json.dumps({"payload": "patch_apply_end"}),
                "/repo",
            ),
            # Claude Bash fail -> pass (uses is_error, NO exit_code field on pass!)
            (
                "ev_cc_c1",
                "claudeCode",
                "s1",
                2,
                None,
                None,
                ts,
                "assistant",
                "tool_call",
                'Bash\n{"command": "pytest -q tests/"}',
                json.dumps({"input": {"command": "pytest -q tests/"}}),
                json.dumps({"tool": "Bash", "tool_use_id": "tu_1"}),
                "/repo",
            ),
            (
                "ev_cc_r1",
                "claudeCode",
                "s1",
                3,
                None,
                None,
                ts,
                "tool",
                "tool_result",
                "1 failed",
                json.dumps({"is_error": True}),
                json.dumps({"tool": "Bash", "tool_use_id": "tu_1", "is_error": True}),
                "/repo",
            ),
            (
                "ev_cc_c2",
                "claudeCode",
                "s1",
                4,
                None,
                None,
                ts,
                "assistant",
                "tool_call",
                'Bash\n{"command": "pytest -q tests/"}',
                json.dumps({"input": {"command": "pytest -q tests/"}}),
                json.dumps({"tool": "Bash", "tool_use_id": "tu_2"}),
                "/repo",
            ),
            (
                "ev_cc_r2",
                "claudeCode",
                "s1",
                5,
                None,
                None,
                ts,
                "tool",
                "tool_result",
                "10 passed",
                json.dumps({}),
                json.dumps({"tool": "Bash", "tool_use_id": "tu_2"}),
                "/repo",
            ),
            # Codex exec_command_end pass
            (
                "ev_cx_chk",
                "codex",
                "s2",
                2,
                None,
                None,
                ts,
                "tool",
                "tool_result",
                "PASS",
                json.dumps(
                    {
                        "command": ["/bin/zsh", "-lc", "teamup integrity check-diff"],
                        "exit_code": 0,
                        "aggregated_output": "PASS",
                    }
                ),
                json.dumps({"payload": "exec_command_end"}),
                "/repo",
            ),
            # Codex exec_command tool_call -> function_call_output tool_result (fail -> pass)
            (
                "ev_cx_fc1",
                "codex",
                "s3",
                1,
                "call_1",
                None,
                ts,
                "assistant",
                "tool_call",
                'exec_command\n{"cmd":"pytest -q"}',
                json.dumps({"arguments": json.dumps({"cmd": "pytest -q"})}),
                json.dumps({"tool": "exec_command"}),
                "/repo",
            ),
            (
                "ev_cx_fo1",
                "codex",
                "s3",
                2,
                None,
                "call_1",
                ts,
                "tool",
                "tool_result",
                "Process exited with code 1\nOutput:\n1 failed",
                None,
                json.dumps({"payload": "function_call_output"}),
                "/repo",
            ),
            (
                "ev_cx_fc2",
                "codex",
                "s3",
                3,
                "call_2",
                None,
                ts,
                "assistant",
                "tool_call",
                'exec_command\n{"cmd":"pytest -q"}',
                json.dumps({"arguments": json.dumps({"cmd": "pytest -q"})}),
                json.dumps({"tool": "exec_command"}),
                "/repo",
            ),
            (
                "ev_cx_fo2",
                "codex",
                "s3",
                4,
                None,
                "call_2",
                ts,
                "tool",
                "tool_result",
                "Process exited with code 0\nOutput:\n12 passed",
                None,
                json.dumps({"payload": "function_call_output"}),
                "/repo",
            ),
        ]
        con.executemany("INSERT INTO events VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", rows)

        n_edits = sig.build_code_edits(con)
        self.assertEqual(n_edits, 2)
        edit_prods = dict(con.execute("SELECT product, file_path FROM code_edits").fetchall())
        self.assertEqual(edit_prods["claudeCode"], "/repo/foo.py")
        self.assertEqual(edit_prods["codex"], "/repo/bar.py")

        n_checks = sig.build_parsed_checks(con)
        self.assertEqual(n_checks, 5)
        chk_map = {
            r[0]: r[1:]
            for r in con.execute(
                "SELECT event_id, check_kind, passed, fail_then_pass FROM parsed_checks"
            ).fetchall()
        }
        self.assertEqual(chk_map["ev_cc_r1"], ("test", False, False))
        self.assertEqual(chk_map["ev_cc_r2"], ("test", True, True))
        self.assertEqual(chk_map["ev_cx_chk"], ("gate", True, False))
        self.assertEqual(chk_map["ev_cx_fo1"], ("test", False, False))
        self.assertEqual(chk_map["ev_cx_fo2"], ("test", True, True))

        # Command classifier must reject grep/rg/cat mentioning pytest while matching real runs.
        self.assertIsNone(sig.classify_check_command('rg -n "pytest|coverage" CURRENT_STATE.md'))
        self.assertIsNone(sig.classify_check_command("cat backend/pytest.ini"))
        self.assertEqual(sig.classify_check_command("cd /repo && .venv/bin/pytest -q tests/"), "test")
        self.assertEqual(sig.classify_check_command("FOO=1 uv run python -m unittest gates/test_traceIntegrityInvariants.py"), "gate")

    def test_claude_file_history_and_codex_runtime_logs(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            fh_root = Path(td) / "file-history" / "sess-abc"
            fh_root.mkdir(parents=True)
            (fh_root / "deadbeef@v2").write_text("print('hi')\n", encoding="utf-8")

            log_db = Path(td) / "logs_2.sqlite"
            sq = sqlite3.connect(log_db)
            sq.execute(
                """
                CREATE TABLE logs (
                    id INTEGER, ts INTEGER, ts_nanos INTEGER, level TEXT, target TEXT,
                    feedback_log_body TEXT, file TEXT, line INTEGER, thread_id TEXT
                )
                """
            )
            sq.execute(
                "INSERT INTO logs VALUES (101, 1796778776, 500000000, 'WARN', 'codex_core::session', 'retry', 'handlers.rs', 42, 'thr-1')"
            )
            sq.commit()
            sq.close()

            con = self._make_events_con()
            n_fh = sig.build_claude_file_history(con, roots=[str(Path(td) / "file-history")])
            n_logs = sig.build_codex_runtime_logs(con, db_paths=[str(log_db)])
            self.assertEqual(n_fh, 1)
            self.assertEqual(n_logs, 1)
            self.assertEqual(
                con.execute("SELECT session_id, file_hash, version FROM claude_file_history").fetchone(),
                ("sess-abc", "deadbeef", 2),
            )
            self.assertEqual(
                con.execute("SELECT log_id, level, thread_id FROM codex_runtime_logs").fetchone(),
                (101, "WARN", "thr-1"),
            )


if __name__ == "__main__":
    unittest.main()
