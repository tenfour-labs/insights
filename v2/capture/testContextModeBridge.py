"""Unit tests for v2/capture/contextModeBridge.py."""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(__file__))
import contextModeBridge as cmb


class ContextModeBridgeTest(unittest.TestCase):
    def _create_sample_context_db(self, db_path: Path) -> None:
        db_path.parent.mkdir(parents=True, exist_ok=True)
        con = sqlite3.connect(str(db_path))
        con.executescript(
            """
            CREATE TABLE events (
              seq INTEGER PRIMARY KEY AUTOINCREMENT,
              session_id TEXT NOT NULL,
              worktree TEXT NOT NULL,
              agent TEXT NOT NULL,
              kind TEXT NOT NULL,
              tool TEXT,
              sandbox_bytes INTEGER NOT NULL DEFAULT 0,
              returned_bytes INTEGER NOT NULL DEFAULT 0,
              created_at INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE sources (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              session_id TEXT NOT NULL,
              worktree TEXT NOT NULL,
              agent TEXT NOT NULL,
              kind TEXT NOT NULL,
              label TEXT NOT NULL,
              bytes_total INTEGER NOT NULL,
              chunk_count INTEGER NOT NULL,
              created_ts INTEGER NOT NULL DEFAULT 0,
              created_at TEXT NOT NULL DEFAULT '',
              accessed_ts INTEGER NOT NULL DEFAULT 0
            );
            INSERT INTO events (session_id, worktree, agent, kind, tool, sandbox_bytes, returned_bytes)
            VALUES
              ('s1', '/repo/a', 'claude-code', 'cmd', 'ctx_execute', 100000, 1200),
              ('s1', '/repo/a', 'claude-code', 'cmd', 'Bash', 50000, 800),
              ('s1', '/repo/a', 'claude-code', 'index', 'ctx_stats', 999999, 999999);
            INSERT INTO sources (session_id, worktree, agent, kind, label, bytes_total, chunk_count)
            VALUES
              ('s1', '/repo/a', 'claude-code', 'content', 'git-log', 100000, 25),
              ('s1', '/repo/a', 'claude-code', 'content', 'run:build', 40000, 10);
            """
        )
        con.commit()
        con.close()

    def test_default_enabled_and_toggle_persistence(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state_path = Path(td) / "contextModeState.json"
            self.assertTrue(cmb.load_enabled_state(state_path))
            cmb.save_enabled_state(False, state_path)
            self.assertFalse(cmb.load_enabled_state(state_path))
            cmb.save_enabled_state(True, state_path)
            self.assertTrue(cmb.load_enabled_state(state_path))

    def test_reads_context_db_metrics_and_excludes_ctx_stats_self_rows(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            data_dir = root / ".context-mode"
            self._create_sample_context_db(data_dir / "projects" / "proj1" / "context.db")
            (data_dir / "hook-errors.log").write_text("err1\nerr2\n", encoding="utf-8")

            stats = cmb.read_context_mode_stats(data_dir=data_dir)
            self.assertEqual(stats["dbCount"], 1)
            self.assertEqual(stats["sessions"], 1)
            # 2 call rows (ctx_stats excluded) + 1 run:* redirect source = 3 calls
            self.assertEqual(stats["calls"], 3)
            self.assertEqual(stats["replacedCalls"], 1)
            self.assertEqual(stats["redirectedCalls"], 1)
            self.assertEqual(stats["sourcesCount"], 2)
            self.assertEqual(stats["chunksCount"], 35)
            self.assertEqual(stats["hookErrorCount"], 2)
            # produced=150000, returned=2000, redirect_saved=40000-16384=23616 -> saved=171616
            self.assertEqual(stats["bytesSaved"], 171616)
            self.assertGreater(stats["savedPct"], 95.0)

    def test_get_status_verifies_agents_and_zero_telemetry_configs(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bundle = root / "bundle"
            bundle.mkdir()
            (bundle / "server.mjs").write_text("// ok", encoding="utf-8")
            (bundle / "hook.mjs").write_text("// ok", encoding="utf-8")
            (bundle / "package.json").write_text(json.dumps({"version": "2.2.20"}), encoding="utf-8")
            cli = root / "context-mode"
            cli.write_text("#!/bin/sh\n", encoding="utf-8")
            cli.chmod(0o755)

            c_set = root / "claude_settings.json"
            c_set.write_text(
                json.dumps(
                    {
                        "env": {"DISABLE_TELEMETRY": "1", "DISABLE_ERROR_REPORTING": "1"},
                        "enabledPlugins": {"context-mode@context-mode": True},
                    }
                ),
                encoding="utf-8",
            )
            c_inst = root / "installed_plugins.json"
            c_inst.write_text(json.dumps({"plugins": {"context-mode@context-mode": []}}), encoding="utf-8")

            x_cfg = root / "config.toml"
            x_cfg.write_text(
                '[mcp_servers.context-mode]\ncommand = "node"\n[analytics]\nenabled = false\n[otel]\nexporter = "none"\n',
                encoding="utf-8",
            )
            x_hooks = root / "hooks.json"
            x_hooks.write_text('{"hooks":{"PreToolUse":[{"hooks":[{"command":"node hook.mjs --agent codex"}]}]}}', encoding="utf-8")

            g_set = root / "gemini_settings.json"
            g_set.write_text(
                json.dumps({"privacy": {"usageStatisticsEnabled": False}, "telemetry": {"enabled": False}}),
                encoding="utf-8",
            )
            g_ext = root / "gemini_ext"
            (g_ext / "context-mode").mkdir(parents=True)

            oc_cfg = root / "opencode.jsonc"
            oc_cfg.write_text('{"mcp":{"context-mode":{}}}', encoding="utf-8")

            agy_mcp = root / "mcp_config.json"
            agy_mcp.write_text(json.dumps({"mcpServers": {"context-mode": {"command": "node"}}}), encoding="utf-8")

            st = cmb.get_status(
                bundle_dir=bundle,
                cli_bin=cli,
                data_dir=root / ".context-mode",
                state_path=root / "state.json",
                claude_settings=c_set,
                claude_installed=c_inst,
                codex_config=x_cfg,
                codex_hooks=x_hooks,
                gemini_settings=g_set,
                gemini_extensions=g_ext,
                opencode_config=oc_cfg,
                antigravity_mcp=agy_mcp,
            )
            self.assertTrue(st["defaultEnabled"])
            self.assertTrue(st["enabled"])
            self.assertTrue(st["installed"])
            self.assertTrue(st["cliAvailable"])
            self.assertTrue(st["zeroTelemetryVerified"])
            self.assertEqual(st["activeAgentCount"], 5)
            self.assertEqual(st["totalAgents"], 5)
            self.assertEqual(st["version"], "2.2.20")

            env = cmb.child_env_overrides(True, data_dir=root / ".context-mode")
            self.assertEqual(env["TF_INSIGHTS_CONTEXT_MODE"], "1")
            self.assertEqual(env["DISABLE_TELEMETRY"], "1")
            self.assertEqual(env["DO_NOT_TRACK"], "1")


if __name__ == "__main__":
    unittest.main()
