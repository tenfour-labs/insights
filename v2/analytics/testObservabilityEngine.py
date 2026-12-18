"""Deterministic unit tests for Phase 4 observabilityEngine.py."""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
V2_ROOT = HERE.parent
if str(V2_ROOT) not in sys.path:
    sys.path.insert(0, str(V2_ROOT))

from analytics import observabilityEngine as oe  # noqa: E402


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class TestObservabilityEngine(unittest.TestCase):
    def test_merge_and_subtract_intervals_no_double_counting(self) -> None:
        merged = oe.merge_intervals([(10.0, 30.0), (20.0, 50.0), (60.0, 70.0), (65.0, 68.0), (5.0, 5.0)])
        self.assertEqual(merged, [(10.0, 50.0), (60.0, 70.0)])

        # Focus [0, 100] minus idle [10, 50] (40s) and [60, 70] (10s) => 50s attended, 50s idle
        att, ov = oe.subtract_intervals(0.0, 100.0, merged)
        self.assertAlmostEqual(att, 50.0, places=5)
        self.assertAlmostEqual(ov, 50.0, places=5)

        # Partial overlap at edges [45, 65] => overlap [45, 50]=5s + [60, 65]=5s => 10s attended
        att2, ov2 = oe.subtract_intervals(45.0, 65.0, merged)
        self.assertAlmostEqual(att2, 10.0, places=5)
        self.assertAlmostEqual(ov2, 10.0, places=5)

    def test_compute_telemetry_attention_idle_subtraction_and_hygiene(self) -> None:
        now = datetime.now(timezone.utc).replace(microsecond=0)
        base = now - timedelta(hours=3)
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "telemetry.sqlite"
            con = sqlite3.connect(str(db))
            con.executescript(
                """
                CREATE TABLE focus_intervals (
                    id INTEGER PRIMARY KEY, app_name TEXT, app_bundle_id TEXT,
                    started_at_utc TEXT, ended_at_utc TEXT, duration_ms INTEGER, is_locked INTEGER
                );
                CREATE TABLE idle_intervals (
                    id INTEGER PRIMARY KEY, started_at_utc TEXT, ended_at_utc TEXT
                );
                CREATE TABLE voice_events (
                    id INTEGER PRIMARY KEY, ts_utc TEXT, source TEXT, status TEXT,
                    audio_seconds REAL, inference_seconds REAL, total_seconds REAL, text_chars INTEGER
                );
                CREATE TABLE shell_events (
                    id INTEGER PRIMARY KEY, ts_utc TEXT, cwd TEXT, git_branch TEXT,
                    exit_code INTEGER, duration_ms INTEGER
                );
                CREATE TABLE watcher_meta (key TEXT PRIMARY KEY, value TEXT);
                """
            )
            # 60 min focus in Ghostty, overlapping a 20 min idle span => 40 min attended
            con.execute(
                "INSERT INTO focus_intervals VALUES (1,'Ghostty','com.mitchellh.ghostty',?,?,3600000,0)",
                (_iso(base), _iso(base + timedelta(minutes=60))),
            )
            # 30 min focus in WezTerm immediately after (gap 30s) => contiguous deep-work block
            con.execute(
                "INSERT INTO focus_intervals VALUES (2,'WezTerm','com.github.wez.wezterm',?,?,1800000,0)",
                (_iso(base + timedelta(minutes=60, seconds=30)), _iso(base + timedelta(minutes=90, seconds=30))),
            )
            # Locked screen span must be excluded
            con.execute(
                "INSERT INTO focus_intervals VALUES (3,'loginwindow','com.apple.loginwindow',?,?,1800000,1)",
                (_iso(base + timedelta(minutes=95)), _iso(base + timedelta(minutes=125))),
            )
            # Two overlapping idle intervals inside Ghostty span [10m..25m] and [20m..30m] => union 20m
            con.execute(
                "INSERT INTO idle_intervals VALUES (1,?,?)",
                (_iso(base + timedelta(minutes=10)), _iso(base + timedelta(minutes=25))),
            )
            con.execute(
                "INSERT INTO idle_intervals VALUES (2,?,?)",
                (_iso(base + timedelta(minutes=20)), _iso(base + timedelta(minutes=30))),
            )
            # Voice events: 1 ok with duration, 1 ok with NULL total_seconds, 1 error
            con.execute(
                "INSERT INTO voice_events VALUES (1,?,'wispr','ok',12.0,0.4,12.4,120)",
                (_iso(base + timedelta(minutes=5)),),
            )
            con.execute(
                "INSERT INTO voice_events VALUES (2,?,'wispr','ok',NULL,0.6,NULL,80)",
                (_iso(base + timedelta(minutes=6)),),
            )
            con.execute(
                "INSERT INTO voice_events VALUES (3,?,'wispr','failed',5.0,0.9,5.9,0)",
                (_iso(base + timedelta(minutes=7)),),
            )
            # Shell events: 1 fail, 3 ok
            for idx, (code, dur) in enumerate([(0, 100), (0, 200), (1, 500), (0, 1000)], start=1):
                con.execute(
                    "INSERT INTO shell_events VALUES (?,?,?, ?,?,?)",
                    (idx, _iso(base + timedelta(minutes=idx)), "/repo", "main", code, dur),
                )
            con.execute("INSERT INTO watcher_meta VALUES ('version','1.2')")
            con.commit()
            con.close()

            res = oe.compute_telemetry_attention(db, days=7)
            self.assertTrue(res["available"])
            # 90 min raw - 20 min idle = 70 min = 1.17h attended; 1.5h raw; 0.33h idle
            self.assertAlmostEqual(res["rawFocusHours"], 1.5, places=2)
            self.assertAlmostEqual(res["idleOverlapHours"], 0.33, places=2)
            self.assertAlmostEqual(res["attendedFocusHours"], 1.17, places=2)
            self.assertEqual(res["contextSwitches"], 2)
            self.assertEqual(res["topApps"][0]["app"], "Ghostty")
            self.assertEqual(res["voice"]["totalEvents"], 3)
            self.assertEqual(res["voice"]["nullDurationCount"], 1)
            self.assertEqual(res["shell"]["failureCount"], 1)
            self.assertAlmostEqual(res["shell"]["failureRatePct"], 25.0, places=1)
            self.assertGreaterEqual(res["attentionHygiene"]["blocks15mPlus"], 1)
            self.assertEqual(res["watcherMeta"]["version"], "1.2")

    def test_reasoning_summary_watchdog_detects_drop_and_models_cache_drift(self) -> None:
        now = datetime.now(timezone.utc).replace(microsecond=0)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sessions_dir = root / "sessions" / "2026" / "12" / "12"
            sessions_dir.mkdir(parents=True)
            cfg = root / "config.toml"
            cfg.write_text(
                'model = "gpt-6.3-astra"\nmodel_reasoning_effort = "ultra"\nmodel_reasoning_summary = "detailed"\n',
                encoding="utf-8",
            )
            mcache = root / "models_cache.json"
            mcache.write_text(
                json.dumps(
                    {
                        "client_version": "0.177.3",
                        "fetched_at": _iso(now),
                        "models": [
                            {
                                "slug": "gpt-6.3-astra",
                                "default_reasoning_summary": "none",
                                "supports_reasoning_summaries": None,
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            rollout = sessions_dir / "rollout-1.jsonl"
            lines = [
                json.dumps({"timestamp": _iso(now), "type": "session_meta", "payload": {"cli_version": "0.177.1"}}),
                json.dumps(
                    {
                        "timestamp": _iso(now),
                        "type": "turn_context",
                        "payload": {"model": "gpt-6.3-astra", "summary": "none"},
                    }
                ),
            ]
            # 12 reasoning blocks: 0 summaries, 12 encrypted_content blobs
            for i in range(12):
                lines.append(
                    json.dumps(
                        {
                            "timestamp": _iso(now + timedelta(seconds=i)),
                            "type": "response_item",
                            "payload": {
                                "type": "reasoning",
                                "summary": [],
                                "encrypted_content": f"gAAAAAB_blob_{i}",
                            },
                        }
                    )
                )
            rollout.write_text("\n".join(lines) + "\n", encoding="utf-8")

            cache: dict[str, tuple[int, int, dict]] = {}
            wd = oe.compute_reasoning_summary_watchdog(
                codex_sessions_dir=root / "sessions",
                codex_config_path=cfg,
                codex_models_cache_path=mcache,
                days=7,
                file_cache=cache,
            )
            self.assertEqual(wd["status"], "alert")
            self.assertEqual(wd["totals"]["reasoningBlocks"], 12)
            self.assertEqual(wd["totals"]["withSummary"], 0)
            self.assertEqual(wd["totals"]["withEncrypted"], 12)
            self.assertEqual(wd["totals"]["encryptedRetentionPct"], 100.0)
            codes = [a["code"] for a in wd["alerts"]]
            self.assertIn("codex_reasoning_summary_drop", codes)
            self.assertIn("models_cache_summary_settings", codes)
            self.assertEqual(len(cache), 1)

    def test_return_lag_excludes_machine_briefs_and_deduplicates_overlap(self) -> None:
        now = datetime.now(timezone.utc).replace(microsecond=0)
        t0 = now - timedelta(minutes=30)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            codex_dir = root / "codex"
            codex_dir.mkdir()
            claude_dir = root / "claude" / "projA"
            claude_dir.mkdir(parents=True)

            # Machine teamup brief session must be excluded
            (codex_dir / "machine.jsonl").write_text(
                "\n".join(
                    [
                        json.dumps(
                            {
                                "timestamp": _iso(t0),
                                "type": "event_msg",
                                "payload": {
                                    "type": "user_message",
                                    "message": "dgm\n\nYou were started by another agent through teamup.",
                                },
                            }
                        ),
                        json.dumps(
                            {
                                "timestamp": _iso(t0 + timedelta(seconds=60)),
                                "type": "event_msg",
                                "payload": {"type": "task_complete"},
                            }
                        ),
                    ]
                )
                + "\n",
                encoding="utf-8",
            )

            # Human Codex session: wait [0..60s] (60s), return lag [60..180s] (120s), wait [180..240s] (60s)
            (codex_dir / "human1.jsonl").write_text(
                "\n".join(
                    [
                        json.dumps({"timestamp": _iso(t0), "type": "event_msg", "payload": {"type": "user_message", "message": "fix bug"}}),
                        json.dumps({"timestamp": _iso(t0 + timedelta(seconds=60)), "type": "event_msg", "payload": {"type": "task_complete"}}),
                        json.dumps({"timestamp": _iso(t0 + timedelta(seconds=180)), "type": "event_msg", "payload": {"type": "user_message", "message": "run tests"}}),
                        json.dumps({"timestamp": _iso(t0 + timedelta(seconds=240)), "type": "event_msg", "payload": {"type": "agent_message"}}),
                    ]
                )
                + "\n",
                encoding="utf-8",
            )

            # Concurrent Claude human session overlapping Codex wait [0..60s] at [30..90s] => union wait [0..90s] (90s) + [180..240s] (60s) = 150s = 2.5 min
            (claude_dir / "human2.jsonl").write_text(
                "\n".join(
                    [
                        json.dumps(
                            {
                                "timestamp": _iso(t0 + timedelta(seconds=30)),
                                "type": "user",
                                "message": {"content": "check schema"},
                            }
                        ),
                        json.dumps(
                            {
                                "timestamp": _iso(t0 + timedelta(seconds=90)),
                                "type": "assistant",
                                "message": {"content": [{"type": "text", "text": "looks good"}]},
                            }
                        ),
                        # Sidechain must be ignored
                        json.dumps(
                            {
                                "timestamp": _iso(t0 + timedelta(seconds=95)),
                                "isSidechain": True,
                                "type": "user",
                                "message": {"content": "subagent prompt"},
                            }
                        ),
                    ]
                )
                + "\n",
                encoding="utf-8",
            )

            wcache: dict = {}
            res = oe.compute_return_lag_and_wait(
                codex_sessions_dir=codex_dir,
                claude_projects_dir=root / "claude",
                days=7,
                file_cache=wcache,
            )
            self.assertEqual(res["machineSessionsExcluded"], 1)
            self.assertEqual(res["humanTurnsObserved"], 3)
            self.assertEqual(res["completedWaitsCount"], 3)
            self.assertAlmostEqual(res["dedupedAgentWaitMinutes"], 2.5, places=1)
            self.assertAlmostEqual(res["dedupedReturnLagMinutes"], 2.0, places=1)
            self.assertEqual(len(wcache), 3)

    def _make_telemetry_db(self, path: Path) -> sqlite3.Connection:
        con = sqlite3.connect(str(path))
        con.executescript(
            """
            CREATE TABLE focus_intervals (
                id INTEGER PRIMARY KEY, app_name TEXT, app_bundle_id TEXT,
                started_at_utc TEXT, ended_at_utc TEXT, duration_ms INTEGER, is_locked INTEGER
            );
            CREATE TABLE idle_intervals (
                id INTEGER PRIMARY KEY, started_at_utc TEXT, ended_at_utc TEXT
            );
            CREATE TABLE voice_events (
                id INTEGER PRIMARY KEY, ts_utc TEXT, source TEXT, status TEXT,
                audio_seconds REAL, inference_seconds REAL, total_seconds REAL, text_chars INTEGER
            );
            CREATE TABLE shell_events (
                id INTEGER PRIMARY KEY, ts_utc TEXT, cwd TEXT, git_branch TEXT,
                exit_code INTEGER, duration_ms INTEGER
            );
            CREATE TABLE watcher_meta (key TEXT PRIMARY KEY, value TEXT);
            """
        )
        return con

    def test_daily_focus_series_honours_requested_window(self) -> None:
        fixed_now = datetime(2026, 12, 20, 12, 0, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "telemetry.sqlite"
            con = self._make_telemetry_db(db)
            # One 10 minute focus span on each of 20 consecutive days, newest two hours before "now".
            for i in range(20):
                start = fixed_now - timedelta(days=i, hours=2)
                con.execute(
                    "INSERT INTO focus_intervals VALUES (?,'Ghostty','com.mitchellh.ghostty',?,?,600000,0)",
                    (i + 1, _iso(start), _iso(start + timedelta(minutes=10))),
                )
            con.commit()
            con.close()

            with mock.patch.object(oe, "_utc_now", return_value=fixed_now):
                wide = oe.compute_telemetry_attention(db, days=30)
                narrow = oe.compute_telemetry_attention(db, days=7)

            wide_days = [d["day"] for d in wide["dailyFocus"]]
            self.assertEqual(len(wide_days), 20, "a 30 day window must return every recorded day, not the last 14")
            self.assertEqual(wide_days, sorted(wide_days))
            self.assertEqual(wide_days[0], "2026-12-01")
            self.assertEqual(wide_days[-1], "2026-12-20")
            self.assertAlmostEqual(wide["attendedFocusHours"], round(20 * 10 / 60.0, 2), places=2)

            narrow_days = [d["day"] for d in narrow["dailyFocus"]]
            self.assertEqual(narrow_days, [f"2026-12-{d:02d}" for d in range(14, 21)])
            self.assertAlmostEqual(narrow["attendedFocusHours"], round(7 * 10 / 60.0, 2), places=2)

    def test_daily_focus_keys_a_span_that_crosses_the_cutoff_to_the_day_inside_the_window(self) -> None:
        fixed_now = datetime(2026, 12, 20, 0, 10, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "telemetry.sqlite"
            con = self._make_telemetry_db(db)
            # Cutoff for days=7 is 2026-12-13T00:10Z. This span starts 30 minutes before it, on Dec 12.
            con.execute(
                "INSERT INTO focus_intervals VALUES (1,'Ghostty','com.mitchellh.ghostty',?,?,3600000,0)",
                ("2026-12-12T23:40:00Z", "2026-12-13T00:40:00Z"),
            )
            con.commit()
            con.close()
            with mock.patch.object(oe, "_utc_now", return_value=fixed_now):
                res = oe.compute_telemetry_attention(db, days=7)
            self.assertEqual([d["day"] for d in res["dailyFocus"]], ["2026-12-13"])
            self.assertAlmostEqual(res["dailyFocus"][0]["attendedHours"], 0.5, places=2)

    def _write_rollout(self, path: Path, day_ts: datetime, model: str, blocks: int, summarized: int) -> None:
        lines = [
            json.dumps({"timestamp": _iso(day_ts), "type": "session_meta", "payload": {"cli_version": "0.177.1"}}),
            json.dumps({"timestamp": _iso(day_ts), "type": "turn_context", "payload": {"model": model, "summary": "detailed"}}),
        ]
        for i in range(blocks):
            lines.append(
                json.dumps(
                    {
                        "timestamp": _iso(day_ts + timedelta(seconds=i)),
                        "type": "response_item",
                        "payload": {
                            "type": "reasoning",
                            "summary": [{"type": "summary_text", "text": "checked the schema"}] if i < summarized else [],
                            "encrypted_content": f"gAAAAAB_blob_{i}",
                        },
                    }
                )
            )
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    def test_watchdog_daily_coverage_returns_every_day_in_window(self) -> None:
        now = datetime.now(timezone.utc).replace(microsecond=0)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sessions_dir = root / "sessions"
            sessions_dir.mkdir()
            # 15 days x 2 models = 30 (day, model) rows. The old series kept only the last 24.
            for d in range(15):
                day_ts = (now - timedelta(days=d)).replace(hour=12, minute=0, second=0)
                for model in ("gpt-6.2-astra", "gpt-6.3-astra"):
                    self._write_rollout(sessions_dir / f"rollout-{d}-{model}.jsonl", day_ts, model, blocks=4, summarized=1)
            # One file last written 20 days ago: outside a 14 day window, inside a 30 day window.
            old = sessions_dir / "rollout-old.jsonl"
            old_ts = (now - timedelta(days=20)).replace(hour=12, minute=0, second=0)
            self._write_rollout(old, old_ts, "gpt-6.1-terra", blocks=5, summarized=5)
            old_epoch = (now - timedelta(days=20)).timestamp()
            os.utime(old, (old_epoch, old_epoch))

            kwargs = dict(
                codex_sessions_dir=sessions_dir,
                codex_config_path=root / "no_cfg.toml",
                codex_models_cache_path=root / "no_cache.json",
            )
            wide = oe.compute_reasoning_summary_watchdog(days=30, file_cache={}, **kwargs)
            narrow = oe.compute_reasoning_summary_watchdog(days=14, file_cache={}, **kwargs)

            self.assertEqual(len(wide["dailyCoverage"]), 31)
            self.assertEqual(len({r["day"] for r in wide["dailyCoverage"]}), 16)
            self.assertEqual(wide["totals"]["reasoningBlocks"], 30 * 4 + 5)
            self.assertEqual(wide["totals"]["withSummary"], 30 * 1 + 5)
            self.assertEqual(wide["modelCliRowsTotal"], 3)
            self.assertEqual(sum(r["reasoningBlocks"] for r in wide["dailyCoverage"]), wide["totals"]["reasoningBlocks"])

            self.assertEqual(len(narrow["dailyCoverage"]), 30)
            self.assertEqual(narrow["totals"]["reasoningBlocks"], 30 * 4)
            self.assertNotIn("gpt-6.1-terra", {r["model"] for r in narrow["dailyCoverage"]})

    def test_service_passes_requested_days_to_wait_lag_and_reports_metric_windows(self) -> None:
        now = datetime.now(timezone.utc).replace(microsecond=0)
        t_old = now - timedelta(days=20)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            codex_dir = root / "codex"
            codex_dir.mkdir()
            # One human turn 20 days ago with a 60 second wait. The file itself was written just now.
            (codex_dir / "human.jsonl").write_text(
                "\n".join(
                    [
                        json.dumps({"timestamp": _iso(t_old), "type": "event_msg", "payload": {"type": "user_message", "message": "fix bug"}}),
                        json.dumps({"timestamp": _iso(t_old + timedelta(seconds=60)), "type": "event_msg", "payload": {"type": "task_complete"}}),
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            svc = oe.ObservabilityService(
                telemetry_db=root / "missing.sqlite",
                codex_sessions_dir=codex_dir,
                codex_config_path=root / "no_cfg.toml",
                codex_models_cache_path=root / "no_cache.json",
                claude_projects_dir=root / "no_claude",
                lake_raw_dir=root / "no_raw",
                cache_ttl_s=60.0,
            )
            s30 = svc.get_snapshot(days=30)
            s14 = svc.get_snapshot(days=14)

            self.assertEqual(s30["waitAndReturnLag"]["windowDays"], 30, "wait lag must use the requested 30 days, not a 14 day cap")
            self.assertEqual(s30["waitAndReturnLag"]["completedWaitsCount"], 1)
            self.assertEqual(s30["waitAndReturnLag"]["p50AgentWaitSecs"], 60.0)
            self.assertEqual(s14["waitAndReturnLag"]["windowDays"], 14)
            self.assertEqual(s14["waitAndReturnLag"]["completedWaitsCount"], 0)
            self.assertIsNone(s14["waitAndReturnLag"]["p50AgentWaitSecs"])
            self.assertEqual(s30["waitAndReturnLag"]["agentWaitBoundsSecs"], [1.0, 3600.0])
            self.assertEqual(s30["waitAndReturnLag"]["returnLagBoundsSecs"], [5.0, 1800.0])

            windows = s30["metricWindows"]
            for key in ("attention", "waitAndReturnLag", "reasoningWatchdog", "warehouseActivity"):
                self.assertEqual(windows[key], {"scope": "window", "windowDays": 30}, key)
            self.assertEqual(windows["costIntelligence"], {"scope": "allIndexedRuns", "windowDays": None})
            self.assertEqual(windows["dailyCapture"], {"scope": "latestSealedSnapshot", "windowDays": None})
            self.assertEqual(s14["metricWindows"]["attention"]["windowDays"], 14)

    def test_cost_summary_lists_every_root_by_cost_and_keeps_unknown_costs(self) -> None:
        class FakeTeamups:
            def list_teamups(self, _qs: dict) -> dict:
                costs = [1.5, 40.0, None, 0.25, 900.0, 3.0, 2.0, 7.0, 0.0, 12.0]
                return {
                    "items": [
                        {
                            "rootId": f"root-{i}",
                            "label": f"run {i}",
                            "repoName": "corpus-warehouse",
                            "launchCount": i + 1,
                            "thinkingCount": i,
                            "dedupedCostUsd": c,
                            "providers": ["codex"],
                            "latestTsUtc": "2026-12-12T00:00:00Z",
                            "findingCount": 2,
                            "verifiedFindingCount": 1,
                        }
                        for i, c in enumerate(costs)
                    ]
                }

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            svc = oe.ObservabilityService(
                teamup_service=FakeTeamups(),
                telemetry_db=root / "missing.sqlite",
                codex_sessions_dir=root / "no_codex",
                codex_config_path=root / "no_cfg.toml",
                codex_models_cache_path=root / "no_cache.json",
                claude_projects_dir=root / "no_claude",
                lake_raw_dir=root / "no_raw",
            )
            cost = svc.get_snapshot(days=7)["costIntelligence"]

        self.assertEqual(cost["rootsCount"], 10)
        self.assertAlmostEqual(cost["totalDedupedCostUsd"], 965.75, places=6)
        self.assertEqual(cost["openFindingsTotal"], 10)
        # The original field keeps its shape: first eight roots in listing order.
        self.assertEqual([r["rootId"] for r in cost["roots"]], [f"root-{i}" for i in range(8)])
        by_cost = cost["rootsByCost"]
        self.assertEqual(len(by_cost), 10)
        self.assertEqual([r["rootId"] for r in by_cost[:3]], ["root-4", "root-1", "root-9"])
        self.assertEqual(by_cost[-1]["rootId"], "root-2")
        self.assertIsNone(by_cost[-1]["dedupedCostUsd"])
        self.assertEqual(cost["unknownCostRoots"], 1)
        known = [r["dedupedCostUsd"] for r in by_cost if r["dedupedCostUsd"] is not None]
        self.assertEqual(known, sorted(known, reverse=True))
        self.assertAlmostEqual(sum(known), cost["totalDedupedCostUsd"], places=6)


    def test_daily_capture_skips_partial_and_service_caches(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            raw_dir = root / "raw"
            sealed = raw_dir / "20261212_100000_daily"
            sealed.mkdir(parents=True)
            (sealed / "manifest.json").write_text(
                json.dumps(
                    {
                        "snapshot": "20261212_100000_daily",
                        "capturedAtUtc": "2026-12-12T17:00:00Z",
                        "filesCount": 100,
                        "totalBytes": 123456,
                        "errors": 0,
                        "permission_gaps": [{"key": "macTelemetry/knowledgeC.db"}],
                        "missing": [],
                    }
                ),
                encoding="utf-8",
            )
            partial = raw_dir / "20261212_110000_daily.partial"
            partial.mkdir(parents=True)
            (partial / "manifest.json").write_text('{"snapshot": "should_skip"}', encoding="utf-8")

            cap = oe.inspect_latest_daily_capture(raw_dir)
            self.assertTrue(cap["available"])
            self.assertEqual(cap["snapshot"], "20261212_100000_daily")
            self.assertEqual(len(cap["permissionGaps"]), 1)

            svc = oe.ObservabilityService(
                telemetry_db=root / "missing.sqlite",
                codex_sessions_dir=root / "no_codex",
                codex_config_path=root / "no_cfg.toml",
                codex_models_cache_path=root / "no_cache.json",
                claude_projects_dir=root / "no_claude",
                lake_raw_dir=raw_dir,
                cache_ttl_s=60.0,
            )
            s1 = svc.get_snapshot(days=14, refresh=False)
            self.assertTrue(s1["ok"])
            self.assertFalse(s1["cached"])
            self.assertEqual(len(s1["frictionDetectors"]), 7)

            s2 = svc.get_snapshot(days=14, refresh=False)
            self.assertTrue(s2["cached"])

            s3 = svc.get_snapshot(days=14, refresh=True)
            self.assertFalse(s3["cached"])

    def test_focus_splits_across_utc_midnight_with_per_day_idle_overlap(self) -> None:
        fixed_now = datetime(2026, 12, 20, 12, 0, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "telemetry.sqlite"
            con = self._make_telemetry_db(db)
            # 2-hour span crossing UTC midnight: 1h on Dec 19 (23:00-24:00) + 1h on Dec 20 (00:00-01:00).
            con.execute(
                "INSERT INTO focus_intervals VALUES (1,'Ghostty','com.mitchellh.ghostty',?,?,7200000,0)",
                ("2026-12-19T23:00:00Z", "2026-12-20T01:00:00Z"),
            )
            # 15 min idle on Dec 19, 30 min idle on Dec 20 => 0.75h Dec 19, 0.50h Dec 20.
            con.execute(
                "INSERT INTO idle_intervals VALUES (1,?,?)",
                ("2026-12-19T23:15:00Z", "2026-12-19T23:30:00Z"),
            )
            con.execute(
                "INSERT INTO idle_intervals VALUES (2,?,?)",
                ("2026-12-20T00:15:00Z", "2026-12-20T00:45:00Z"),
            )
            con.commit()
            con.close()
            with mock.patch.object(oe, "_utc_now", return_value=fixed_now):
                res = oe.compute_telemetry_attention(db, days=7)
            by_day = {d["day"]: d["attendedHours"] for d in res["dailyFocus"]}
            self.assertAlmostEqual(by_day.get("2026-12-19", 0.0), 0.75, places=2)
            self.assertAlmostEqual(by_day.get("2026-12-20", 0.0), 0.50, places=2)
            self.assertAlmostEqual(res["attendedFocusHours"], 1.25, places=2)

    def test_watchdog_filters_events_by_timestamp_and_tracks_model_switches(self) -> None:
        now = datetime.now(timezone.utc).replace(microsecond=0)
        old_ts = (now - timedelta(days=20)).replace(hour=12, minute=0, second=0)
        new_ts = (now - timedelta(days=1)).replace(hour=12, minute=0, second=0)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sessions_dir = root / "sessions"
            sessions_dir.mkdir()
            # One resumed file whose mtime is today, with 3 old blocks under gpt-6.1-terra and 2 recent blocks under gpt-6.3-astra.
            rollout = sessions_dir / "rollout-resumed.jsonl"
            lines = [
                json.dumps({"timestamp": _iso(old_ts), "type": "session_meta", "payload": {"cli_version": "0.177.4"}}),
                json.dumps({"timestamp": _iso(old_ts), "type": "turn_context", "payload": {"model": "gpt-6.1-terra", "summary": "detailed"}}),
            ]
            for i in range(3):
                lines.append(
                    json.dumps(
                        {
                            "timestamp": _iso(old_ts + timedelta(seconds=i)),
                            "type": "response_item",
                            "payload": {
                                "type": "reasoning",
                                "summary": [{"type": "summary_text", "text": "old summary"}],
                                "encrypted_content": f"old_blob_{i}",
                            },
                        }
                    )
                )
            lines.append(
                json.dumps({"timestamp": _iso(new_ts), "type": "turn_context", "payload": {"model": "gpt-6.3-astra", "summary": "none"}})
            )
            for i in range(2):
                lines.append(
                    json.dumps(
                        {
                            "timestamp": _iso(new_ts + timedelta(seconds=i)),
                            "type": "response_item",
                            "payload": {
                                "type": "reasoning",
                                "summary": [],
                                "encrypted_content": f"new_blob_{i}",
                            },
                        }
                    )
                )
            rollout.write_text("\n".join(lines) + "\n", encoding="utf-8")

            kwargs = dict(
                codex_sessions_dir=sessions_dir,
                codex_config_path=root / "no_cfg.toml",
                codex_models_cache_path=root / "no_cache.json",
            )
            narrow = oe.compute_reasoning_summary_watchdog(days=7, file_cache={}, **kwargs)
            self.assertEqual(narrow["totals"]["reasoningBlocks"], 2)
            self.assertEqual(narrow["totals"]["withSummary"], 0)
            self.assertEqual({r["model"] for r in narrow["byModelAndCli"]}, {"gpt-6.3-astra"})
            self.assertEqual({r["day"] for r in narrow["dailyCoverage"]}, {new_ts.strftime("%Y-%m-%d")})

            wide = oe.compute_reasoning_summary_watchdog(days=30, file_cache={}, **kwargs)
            self.assertEqual(wide["totals"]["reasoningBlocks"], 5)
            self.assertEqual(wide["totals"]["withSummary"], 3)
            self.assertEqual({r["model"] for r in wide["byModelAndCli"]}, {"gpt-6.1-terra", "gpt-6.3-astra"})
            self.assertEqual(
                {r["day"] for r in wide["dailyCoverage"]},
                {old_ts.strftime("%Y-%m-%d"), new_ts.strftime("%Y-%m-%d")},
            )


if __name__ == "__main__":
    unittest.main()
