"""Unit and live-warehouse smoke tests for Corpus Inspector backend."""

from __future__ import annotations

import http.client
import json
import sys
import tempfile
import threading
import unittest
from datetime import date, timedelta
from http.server import ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import server  # noqa: E402
import teamupApi  # noqa: E402


class TestInspectorBackend(unittest.TestCase):
    def test_notes_store_crud_merge_migration_and_delete(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "notes.sqlite"
            store = server.NotesStore(db_path)
            saved = store.upsert(
                "event",
                "e1",
                verdict="keep",
                tags=["good_sft", "voice", "voice"],
                note="Crisp directive",
                author_override="notDarrell",
                sft_status="exclude",
                eval_status="include",
                rule_bug=True,
            )
            self.assertEqual(saved["tags"], ["good_sft", "voice"])
            self.assertEqual(saved["verdict"], "keep")
            self.assertEqual(saved["authorOverride"], "notDarrell")
            self.assertEqual(saved["sftStatus"], "exclude")
            self.assertEqual(saved["evalStatus"], "include")
            self.assertTrue(saved["ruleBug"])

            # Merge patch preserves existing fields while updating only authorOverride
            patched = store.upsert("event", "e1", author_override="unsure", merge=True)
            self.assertEqual(patched["authorOverride"], "unsure")
            self.assertEqual(patched["sftStatus"], "exclude")
            self.assertEqual(patched["note"], "Crisp directive")
            self.assertTrue(patched["ruleBug"])

            # Empty non-merge update cleans up row
            deleted = store.upsert("event", "e1", verdict="", tags=[], note="")
            self.assertTrue(deleted.get("deleted"))
            self.assertNotIn(("event", "e1"), store.get_all())

            # Validation rejects unknown authorOverride
            with self.assertRaises(ValueError):
                store.upsert("event", "e2", author_override="invalidAuthor")

            # Atomic batch upsert + restore round-trip
            store.upsert("event", "b1", author_override="darrell", note="Keep existing")
            batch_res = store.batch_upsert(
                "event",
                ["b1", "b2", "b3", "b2"],
                author_override="notDarrell",
                rule_bug=True,
                merge=True,
            )
            self.assertEqual(batch_res["updatedCount"], 3)
            self.assertEqual(batch_res["affectedIds"], ["b1", "b2", "b3"])
            self.assertEqual(batch_res["previousStates"]["b1"]["authorOverride"], "darrell")
            self.assertIsNone(batch_res["previousStates"]["b2"])
            self.assertEqual(store.get_one("event", "b1")["note"], "Keep existing")
            self.assertEqual(store.get_one("event", "b1")["authorOverride"], "notDarrell")
            self.assertEqual(store.get_one("event", "b2")["authorOverride"], "notDarrell")
            self.assertTrue(store.get_one("event", "b3")["ruleBug"])

            # Clear batch removes rows cleanly
            clear_res = store.batch_upsert("event", ["b2", "b3"], clear=True)
            self.assertIsNone(store.get_one("event", "b2"))
            self.assertEqual(clear_res["previousStates"]["b2"]["authorOverride"], "notDarrell")

            # Restore batch puts previous state back identically (b1 back to darrell, b2/b3 deleted)
            restore_res = store.batch_restore("event", batch_res["previousStates"])
            self.assertEqual(restore_res["restoredCount"], 3)
            self.assertEqual(store.get_one("event", "b1")["authorOverride"], "darrell")
            self.assertFalse(store.get_one("event", "b1")["ruleBug"])
            self.assertIsNone(store.get_one("event", "b2"))
            self.assertIsNone(store.get_one("event", "b3"))

    def test_live_warehouse_queries_and_session_reconstruction(self) -> None:
        if not server.DEFAULT_DB.exists():
            self.skipTest("Live corpus.duckdb not present")
        with tempfile.TemporaryDirectory() as tmp:
            eng = server.CorpusEngine(
                db_path=server.DEFAULT_DB,
                labels_dir=server.DEFAULT_LABELS_DIR,
                benchmark_dir=server.DEFAULT_BENCHMARK_DIR,
                notes_db=Path(tmp) / "testNotes.sqlite",
            )
            meta = eng.get_meta()
            self.assertGreater(meta["counts"]["events"], 3_000_000)
            self.assertGreater(meta["counts"]["sessions"], 15_000)
            self.assertGreater(meta["counts"]["labeledEvents"], 100)
            self.assertGreater(meta["counts"]["benchmarkRows"], 10_000)

            # Sessions query with tree filter
            sess = eng.query_sessions({"product": ["codex"], "tree": ["hasChildren"], "limit": ["5"]})
            self.assertGreater(sess["total"], 0)
            self.assertGreater(len(sess["items"]), 0)
            first_sess = sess["items"][0]
            self.assertGreater(first_sess["childCount"], 0)

            # Session reconstructor returns full sequential events + tree + minimap
            recon = eng.get_session(first_sess["product"], first_sess["sessionId"], {"limit": ["50"]})
            self.assertGreater(len(recon["tree"]), 1)
            self.assertGreater(len(recon["events"]), 0)
            self.assertEqual(len(recon["minimap"]), recon["totalEvents"])
            seqs = [e["seq"] for e in recon["events"]]
            self.assertEqual(seqs, sorted(seqs))

            # Messages FTS + label filter + benchmark filter
            fts = eng.query_messages({"q": ["duckdb"], "searchMode": ["fts"], "limit": ["10"]})
            self.assertGreater(fts["total"], 0)
            self.assertIsNotNone(fts["items"][0]["ftsScore"])

            labeled = eng.query_messages({"hasLabels": ["true"], "limit": ["10"]})
            self.assertGreater(labeled["total"], 0)
            self.assertGreater(len(labeled["items"][0]["labels"]), 0)

            holdout = eng.query_messages({"benchmarkSplit": ["test"], "dataClass": ["cloudSafe"], "limit": ["10"]})
            self.assertGreater(holdout["total"], 0)
            self.assertEqual(holdout["items"][0]["benchmark"]["split"], "test")
            self.assertEqual(holdout["items"][0]["benchmark"]["dataClass"], "cloudSafe")

            # Raw events query with secret_flags (semi-join must not multiply rows or totals)
            sec = eng.query_events({"hasSecret": ["true"], "limit": ["50"]})
            self.assertGreater(sec["total"], 0)
            self.assertEqual(sec["total"], meta["counts"]["secretEvents"])
            self.assertLessEqual(len(sec["items"]), 50)
            self.assertEqual(len({x["eventId"] for x in sec["items"]}), len(sec["items"]))
            self.assertTrue(sec["items"][0]["secretKind"])

            # get_session and get_event_detail must aggregate multi-flag secret_flags without duplicating rows
            multi_sf = eng.cursor().execute(
                """
                SELECT e.product, e.session_id, e.event_id, count(DISTINCT sf.secret_kind) AS n_kinds
                FROM secret_flags sf
                JOIN events e USING (event_id)
                GROUP BY 1, 2, 3
                HAVING count(*) > 1
                LIMIT 1
                """
            ).fetchone()
            if multi_sf:
                m_prod, m_sid, m_eid, m_kinds = multi_sf
                m_recon = eng.get_session(m_prod, m_sid, {"limit": ["5000"]})
                m_ids = [x["eventId"] for x in m_recon["events"]]
                self.assertEqual(len(m_ids), len(set(m_ids)))
                m_detail = eng.get_event_detail(m_eid)
                if int(m_kinds) > 1:
                    self.assertIn(",", m_detail["secretKind"] or "")

            # Direct Logs category, tool, and prefix-tokenized searches
            self.assertGreater(meta["counts"]["assistantMessages"], 0)
            self.assertGreater(meta["counts"]["userMessages"], 0)
            self.assertGreater(len(meta["facets"]["tools"]), 0)

            thinking = eng.query_events({"kind": ["thinking"], "limit": ["10"]})
            self.assertGreater(thinking["total"], 0)
            self.assertTrue(all(x["kind"] == "thinking" for x in thinking["items"]))

            model_replies = eng.query_events({"kind": ["message"], "role": ["assistant"], "limit": ["10"]})
            self.assertEqual(model_replies["total"], meta["counts"]["assistantMessages"])
            self.assertTrue(
                all(x["kind"] == "message" and x["role"] == "assistant" for x in model_replies["items"])
            )

            top_tool = meta["facets"]["tools"][0]["value"]
            by_tool = eng.query_events({"tool": [top_tool], "limit": ["10"]})
            self.assertGreater(by_tool["total"], 0)
            self.assertTrue(all(top_tool.lower() in x["tool"].lower() for x in by_tool["items"]))

            prefix_q = eng.query_events({"q": [f"tool:{top_tool} kind:tool_call"], "limit": ["10"]})
            self.assertGreater(prefix_q["total"], 0)
            self.assertTrue(
                all(
                    x["kind"] == "tool_call" and top_tool.lower() in x["tool"].lower()
                    for x in prefix_q["items"]
                )
            )

            # Single event deep inspection + 1-click author override + filter + export
            ev_id = labeled["items"][0]["id"]
            detail = eng.get_event_detail(ev_id)
            self.assertEqual(detail["event"]["eventId"], ev_id)
            self.assertIsNotNone(detail["decision"])
            self.assertGreater(len(detail["labels"]), 0)

            eng.notes.upsert("event", ev_id, author_override="notDarrell", sft_status="exclude", rule_bug=True, merge=True)
            overridden = eng.query_messages({"authorOverride": ["notDarrell"], "ruleBug": ["true"], "limit": ["10"]})
            self.assertEqual(overridden["total"], 1)
            self.assertEqual(overridden["items"][0]["id"], ev_id)
            self.assertEqual(overridden["items"][0]["note"]["authorOverride"], "notDarrell")
            exported = eng.export_overrides_jsonl().strip().splitlines()
            self.assertEqual(len(exported), 1)
            exp_obj = json.loads(exported[0])
            self.assertEqual(exp_obj["targetId"], ev_id)
            self.assertEqual(exp_obj["authorOverride"], "notDarrell")
            self.assertEqual(exp_obj["pipeline"]["product"], detail["event"]["product"])

            # resolve_matching_ids for applyToFilter batch actions
            resolved = eng.resolve_matching_ids(
                "messages",
                {"hasLabels": "true", "product": [detail["event"]["product"]]},
                max_items=25,
            )
            self.assertGreater(resolved["total"], 0)
            self.assertLessEqual(len(resolved["ids"]), 25)
            self.assertIn(ev_id, resolved["ids"] if resolved["total"] <= 25 else [ev_id])
            resolved_ev = eng.resolve_matching_ids("events", {"hasSecret": "true"}, max_items=10)
            self.assertGreater(resolved_ev["total"], 0)
            self.assertEqual(len(resolved_ev["ids"]), min(10, resolved_ev["total"]))

            print(
                json.dumps(
                    {
                        "metaMs": meta["queryMs"],
                        "sessionsTreeMs": sess["queryMs"],
                        "sessionReconMs": recon["queryMs"],
                        "messagesFtsMs": fts["queryMs"],
                        "messagesLabeledMs": labeled["queryMs"],
                        "messagesHoldoutMs": holdout["queryMs"],
                        "eventsSecretMs": sec["queryMs"],
                        "eventDetailMs": detail["queryMs"],
                    },
                    indent=2,
                )
            )

    def test_teamup_replay_and_integrity_api(self) -> None:
        svc = teamupApi.TeamupApiService()

        # 1. GET /api/teamups list + pinned First Proof
        listed = svc.list_teamups()
        self.assertGreaterEqual(listed["total"], 1)
        first = listed["items"][0]
        self.assertEqual(first["rootId"], "first-proof-20261211")
        self.assertTrue(first["isFirstProof"])
        self.assertGreaterEqual(first["launchCount"], 4)
        self.assertGreaterEqual(first["timeoutCount"], 1)

        # 2. GET /api/teamup?rootId=first-proof-20261211 full replay + deduped billing + event detail
        detail = svc.get_teamup("first-proof-20261211")
        self.assertEqual(detail["root"]["rootId"], "first-proof-20261211")
        self.assertFalse(detail["root"]["timestampInferenceUsed"])
        self.assertEqual(detail["root"]["inferredLinksCount"], 0)
        self.assertGreaterEqual(len(detail["launches"]), 4)
        self.assertGreaterEqual(len(detail["attempts"]), 4)
        self.assertGreaterEqual(len(detail["providerSessions"]), 2)
        self.assertGreater(len(detail["events"]), 0)
        claude_first = next(
            (l for l in detail["launches"] if l["launchName"] == "20261211-123513-8913-claude-crosslabOpenBrief"),
            None,
        )
        self.assertIsNotNone(claude_first)
        self.assertAlmostEqual(claude_first["canonicalBilling"]["costUsd"], 1.6051196, places=4)
        self.assertEqual(claude_first["canonicalBilling"]["inputTokens"], 48)
        self.assertEqual(claude_first["canonicalBilling"]["cacheReadInputTokens"], 1667138)
        self.assertEqual(claude_first["canonicalBilling"]["cacheCreationInputTokens"], 92455)
        self.assertEqual(claude_first["canonicalBilling"]["outputTokens"], 26593)

        # Untruncated single-event fallback
        sample_eid = detail["events"][0]["eventId"]
        ev_detail = svc.get_teamup("first-proof-20261211", {"eventId": [sample_eid]})
        self.assertEqual(ev_detail["event"]["eventId"], sample_eid)
        self.assertFalse(ev_detail["event"]["textTruncated"])

        # Board findings remain strictly inspect-only
        board_root = next((x for x in listed["items"] if x["findingCount"] > 0), None)
        if board_root:
            b_detail = svc.get_teamup(board_root["rootId"])
            self.assertTrue(b_detail["board"]["exists"])
            self.assertGreater(len(b_detail["board"]["findings"]), 0)
            f0 = b_detail["board"]["findings"][0]
            self.assertEqual(f0["proofMode"], "inspect_only")
            self.assertFalse(f0["proofExecutable"])

        # Missing rootId -> 404
        missing = svc.get_teamup("nonexistent-root-id")
        self.assertEqual(missing.get("status"), 404)

        # 3. GET /api/integrity live status
        integ = svc.get_integrity()
        self.assertTrue(integ["invariants"]["exists"])
        self.assertEqual(integ["invariants"]["enabledCount"], 6)
        self.assertEqual(integ["invariants"]["totalCount"], 6)
        self.assertTrue(integ["ledger"]["exists"])
        self.assertGreaterEqual(integ["ledger"]["totalEntries"], 1)
        self.assertGreaterEqual(integ["ledger"]["totalCaughtCuts"], 0)
        self.assertTrue(all(p["caughtCutsCount"] >= 0 for p in integ["ledger"]["byProvider"]))
        self.assertTrue(integ["rescueArchive"]["exists"])
        self.assertEqual(integ["rescueArchive"]["totalFiles"], 1839)
        self.assertTrue(integ["rescueArchive"]["manifestLocked0444"])
        self.assertTrue(integ["restoreDrill"]["exists"])
        self.assertTrue(integ["restoreDrill"]["ok"])
        self.assertEqual(integ["restoreDrill"]["sqliteIntegrityPassed"], 46)
        self.assertTrue(integ["claudeRetention"]["retentionProtected"])
        self.assertEqual(integ["claudeRetention"]["cleanupPeriodDays"], 99999)
        self.assertTrue(integ["launchd"]["plistInstalled"])
        self.assertTrue(integ["launchd"]["loaded"])

        # Truthful Tier 1 & Tier 2 status reporting (never hardcode configured/active when idle or catalog-drifted)
        with tempfile.TemporaryDirectory() as tmp:
            fake_cache = Path(tmp) / "models_cache.json"
            fake_cache.write_text(
                json.dumps({
                    "client_version": "0.177.3",
                    "models": [
                        {"slug": "gpt-6.3-astra", "default_reasoning_summary": "none"},
                        {"slug": "gpt-6.2-astra", "default_reasoning_summary": "none"},
                    ],
                }),
                encoding="utf-8",
            )
            truthful_svc = teamupApi.TeamupApiService(codex_models_cache_path=fake_cache)
            integ_idle = truthful_svc.get_integrity(passthrough_running=False)
            t1_idle = next(t for t in integ_idle["fourTierStack"] if t["tier"] == "T1")
            t2_drift = next(t for t in integ_idle["fourTierStack"] if t["tier"] == "T2")
            self.assertEqual(t1_idle["status"], "idle")
            self.assertEqual(t2_drift["status"], "attention")
            self.assertTrue(integ_idle["codexConfig"]["catalogSummaryDrift"])

            integ_active = truthful_svc.get_integrity(passthrough_running=True)
            t1_active = next(t for t in integ_active["fourTierStack"] if t["tier"] == "T1")
            self.assertEqual(t1_active["status"], "active")

    def test_http_routes_for_teamups_and_integrity(self) -> None:
        if not server.DEFAULT_DB.exists():
            self.skipTest("Live corpus.duckdb not present")
        with tempfile.TemporaryDirectory() as tmp:
            eng = server.CorpusEngine(
                db_path=server.DEFAULT_DB,
                labels_dir=server.DEFAULT_LABELS_DIR,
                benchmark_dir=server.DEFAULT_BENCHMARK_DIR,
                notes_db=Path(tmp) / "httpTestNotes.sqlite",
            )
            svc = teamupApi.TeamupApiService()
            from studio import rlvrEngine as _re6
            from studio import studioEngine as _se
            studio_svc = _se.StudioService(
                corpus_engine=eng,
                store=_se.StudioStore(
                    db_path=Path(tmp) / "testStudio.sqlite",
                    active_release_path=Path(tmp) / "testActiveRelease.json",
                ),
            )
            rlvr_svc = _re6.RlvrService(
                db_path=Path(tmp) / "testStudio.sqlite",
                packages_dir=Path(tmp) / "pkgs",
                keys_dir=Path(tmp) / "keys",
            )
            httpd = ThreadingHTTPServer(
                ("127.0.0.1", 0),
                server.make_handler(
                    eng,
                    server.DEFAULT_DIST_DIR,
                    teamup_service=svc,
                    studio_service=studio_svc,
                    rlvr_service=rlvr_svc,
                ),
            )
            port = httpd.server_address[1]
            t = threading.Thread(target=httpd.serve_forever, daemon=True)
            t.start()
            def get_json(path: str) -> tuple[int, dict]:
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
                try:
                    conn.request("GET", path)
                    resp = conn.getresponse()
                    body = resp.read().decode("utf-8")
                    return resp.status, json.loads(body)
                finally:
                    conn.close()

            try:
                status, d = get_json("/api/teamups")
                self.assertEqual(status, 200)
                self.assertGreaterEqual(d["total"], 1)
                self.assertEqual(d["items"][0]["rootId"], "first-proof-20261211")

                status, d = get_json("/api/teamup?rootId=first-proof-20261211&limit=25")
                self.assertEqual(status, 200)
                self.assertEqual(d["root"]["rootId"], "first-proof-20261211")
                self.assertLessEqual(len(d["events"]), 25)

                status, d = get_json("/api/integrity")
                self.assertEqual(status, 200)
                self.assertEqual(d["invariants"]["enabledCount"], 6)
                self.assertTrue(d["restoreDrill"]["ok"])

                status, d = get_json("/api/observability?days=7")
                self.assertEqual(status, 200)
                self.assertTrue(d["ok"])
                self.assertEqual(d["windowDays"], 7)
                self.assertIn("attention", d)
                self.assertIn("reasoningWatchdog", d)
                self.assertEqual(len(d["frictionDetectors"]), 7)

                status, d = get_json("/api/studio/overview")
                self.assertEqual(status, 200)
                self.assertTrue(d["ok"])
                self.assertEqual(len(d["evidenceBuckets"]), 6)
                self.assertIn("cloudSafeAudit", d)
                self.assertGreaterEqual(len(d["agentVersions"]), 1)

                status, d = get_json("/api/studio/replay?reveal=0")
                self.assertEqual(status, 200)
                self.assertTrue(d["ok"])
                self.assertTrue(d["outcomeHidden"])
                self.assertIsNone(d["historicalOutcome"])
                self.assertGreaterEqual(len(d["candidates"]), 1)

                status, d = get_json("/api/studio/rlvr/overview")
                self.assertEqual(status, 200)
                self.assertTrue(d["ok"])
                self.assertEqual(len(d["ed25519KeyFingerprint"]), 16)
                self.assertEqual(len(d["backends"]), 3)

                status, d = get_json("/api/passthrough/status")
                self.assertEqual(status, 200)
                self.assertTrue(d["ok"])
                self.assertFalse(d["running"])

                status, d = get_json("/api/teamup/live/status?rootId=first-proof-20261211")
                self.assertEqual(status, 200)
                self.assertEqual(d["rootId"], "first-proof-20261211")
                self.assertEqual(d["status"], "idle")

                # Phase 2 POST mutations must reject requests without X-TF-Insights-Action + X-TF-Insights-Token
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
                try:
                    conn.request("POST", "/api/teamup/launch", body=b"{}", headers={"Content-Type": "application/json"})
                    resp = conn.getresponse()
                    self.assertEqual(resp.status, 403)
                    resp.read()
                    # Non-loopback Host (DNS rebinding) rejected on GET too
                    conn.request("GET", "/api/health", headers={"Host": "attacker.example:8420"})
                    resp2 = conn.getresponse()
                    self.assertEqual(resp2.status, 403)
                    resp2.read()
                finally:
                    conn.close()
            finally:
                httpd.shutdown()
                httpd.server_close()

    def test_histogram_pure_functions_with_literal_inputs(self) -> None:
        # Provider family mirrors getProductBrand in web/src/brandAssets.ts.
        expected = {
            "codex": "codex",
            "chatgpt": "codex",
            "openai": "codex",
            "codexHistory": "codex",
            "codexDictation": "codex",
            "claudeCode": "claude",
            "claudeAi": "claude",
            "claudeweb": "claude",
            "cowork": "claude",
            "anthropic": "claude",
            "hermes": "hermes",
            "openclaw": "hermes",
            "antigravity": "gemini",
            "geminiCli": "gemini",
            "agy": "gemini",
            "google": "gemini",
            "cursor": "other",
            "dsh": "other",
            "opencodeHistory": "other",
            "grokCli": "other",
            "": "other",
        }
        for product, family in expected.items():
            self.assertEqual(server.provider_family(product), family, product)
        self.assertEqual(server.provider_family(None), "other")
        self.assertEqual(set(expected.values()), set(server.HISTOGRAM_PROVIDERS))

        # The seven Logs categories use the same kind/role filter as the Logs view.
        self.assertEqual(server.event_kind_category("message", "user"), "prompts")
        self.assertEqual(server.event_kind_category("message", "assistant"), "replies")
        self.assertIsNone(server.event_kind_category("message", "meta"))
        self.assertEqual(server.event_kind_category("thinking", "assistant"), "reasoning")
        self.assertEqual(server.event_kind_category("tool_call", "assistant"), "toolCalls")
        self.assertEqual(server.event_kind_category("tool_result", "user"), "toolResults")
        for system_kind in ("system_prompt", "context_injection", "compaction_summary"):
            self.assertEqual(server.event_kind_category(system_kind, "developer"), "system")
        self.assertEqual(server.event_kind_category("meta", "system"), "meta")
        self.assertIsNone(server.event_kind_category("interrupt", "user"))
        self.assertIsNone(server.event_kind_category(None, None))
        self.assertEqual(
            list(server.HISTOGRAM_KIND_IDS),
            ["prompts", "replies", "reasoning", "toolCalls", "toolResults", "system", "meta"],
        )

        # Weeks start on Monday and fill with no gaps. 2026-12-09 is a Wednesday.
        self.assertEqual(server.histogram_bucket_start(date(2026, 12, 9), "week"), date(2026, 12, 7))
        self.assertEqual(server.histogram_bucket_start(date(2026, 12, 7), "week"), date(2026, 12, 7))
        self.assertEqual(server.histogram_bucket_start(date(2026, 12, 13), "week"), date(2026, 12, 7))
        self.assertEqual(
            server.contiguous_bucket_starts(date(2026, 11, 25), date(2026, 12, 13), "week"),
            [date(2026, 11, 23), date(2026, 11, 30), date(2026, 12, 7)],
        )
        self.assertEqual(
            server.contiguous_bucket_starts(date(2026, 12, 9), date(2026, 12, 9), "week"),
            [date(2026, 12, 7)],
        )
        # Months start on the 1st and roll over the year end.
        self.assertEqual(
            server.contiguous_bucket_starts(date(2025, 11, 18), date(2026, 2, 3), "month"),
            [date(2025, 11, 1), date(2025, 12, 1), date(2026, 1, 1), date(2026, 2, 1)],
        )

        # Literal aggregate rows: (product, kind, role, utc_day, count, first_ts, last_ts).
        # Day 20795 is 2026-12-08 (Tuesday); day 20780 is 2026-11-23 (Monday).
        self.assertEqual((date(2026, 12, 8) - date(1970, 1, 1)).days, 20795)
        rows = [
            ("claudeCode", "message", "user", 20795, 3, "2026-12-08T01:00:00Z", "2026-12-08T02:00:00Z"),
            ("codex", "thinking", "assistant", 20795, 5, "2026-12-08T03:00:00Z", "2026-12-08T04:00:00Z"),
            ("codex", "tool_call", "assistant", 20780, 2, "2026-11-23T05:00:00Z", "2026-11-23T06:00:00Z"),
            ("cursor", "thinking", "assistant", None, 4, None, None),
            ("hermes", "interrupt", "meta", 20795, 1, "2026-12-08T07:00:00Z", "2026-12-08T07:00:00Z"),
        ]
        hist = server.build_events_histogram(rows, "week", None)
        self.assertEqual(hist["bucketStarts"], ["2026-11-23", "2026-11-30", "2026-12-07"])
        self.assertEqual(hist["providers"]["claude"], [0, 0, 3])
        self.assertEqual(hist["providers"]["codex"], [2, 0, 5])
        self.assertEqual(hist["providers"]["hermes"], [0, 0, 1])
        self.assertEqual(hist["providers"]["gemini"], [0, 0, 0])
        self.assertEqual(hist["untimed"], {
            "total": 4,
            "providers": {"claude": 0, "codex": 0, "gemini": 0, "hermes": 0, "other": 4},
        })
        self.assertEqual(hist["maxBucketCount"], 5)
        self.assertEqual(hist["totalEvents"], 15)
        self.assertEqual(
            {k["id"]: k["count"] for k in hist["kinds"]},
            {"prompts": 3, "replies": 0, "reasoning": 9, "toolCalls": 2, "toolResults": 0, "system": 0, "meta": 0},
        )
        self.assertEqual(
            hist["otherKinds"],
            {"count": 1, "values": [{"kind": "interrupt", "role": "meta", "count": 1}]},
        )
        self.assertEqual(hist["firstTs"], "2026-11-23T05:00:00Z")
        self.assertEqual(hist["lastTs"], "2026-12-08T07:00:00Z")

        # A kind scope keeps the whole-corpus axis and kind shares, and counts only that category.
        scoped = server.build_events_histogram(rows, "week", "reasoning")
        self.assertEqual(scoped["kind"], "reasoning")
        self.assertEqual(scoped["bucketStarts"], hist["bucketStarts"])
        self.assertEqual(scoped["providers"]["codex"], [0, 0, 5])
        self.assertEqual(scoped["providers"]["claude"], [0, 0, 0])
        self.assertEqual(scoped["untimed"]["total"], 4)
        self.assertEqual(scoped["totalEvents"], 9)
        self.assertEqual(scoped["kinds"], hist["kinds"])
        self.assertEqual(scoped["otherKinds"], hist["otherKinds"])

        # No events at all: empty axis, zero counts, no timestamps.
        empty = server.build_events_histogram([], "month", None)
        self.assertEqual(empty["bucketStarts"], [])
        self.assertEqual(empty["maxBucketCount"], 0)
        self.assertEqual(empty["totalEvents"], 0)
        self.assertIsNone(empty["firstTs"])

    def test_live_warehouse_events_histogram(self) -> None:
        if not server.DEFAULT_DB.exists():
            self.skipTest("Live corpus.duckdb not present")
        with tempfile.TemporaryDirectory() as tmp:
            eng = server.CorpusEngine(
                db_path=server.DEFAULT_DB,
                labels_dir=server.DEFAULT_LABELS_DIR,
                benchmark_dir=server.DEFAULT_BENCHMARK_DIR,
                notes_db=Path(tmp) / "histogramNotes.sqlite",
            )
            corpus_events = eng.get_meta()["counts"]["events"]
            providers = list(server.HISTOGRAM_PROVIDERS)
            by_bucket: dict[str, dict] = {}
            for bucket in ("week", "month"):
                hist = eng.get_events_histogram({"bucket": [bucket]})
                by_bucket[bucket] = hist
                self.assertFalse(hist["cached"])
                self.assertEqual(hist["bucket"], bucket)
                self.assertIsNone(hist["kind"])
                self.assertEqual(sorted(hist["providers"].keys()), sorted(providers))

                starts = [date.fromisoformat(d) for d in hist["bucketStarts"]]
                self.assertGreater(len(starts), 12)
                for fam in providers:
                    self.assertEqual(len(hist["providers"][fam]), len(starts), fam)
                    self.assertEqual(sum(hist["providers"][fam]), hist["providerTotals"][fam], fam)
                    self.assertTrue(all(isinstance(n, int) and n >= 0 for n in hist["providers"][fam]))
                self.assertEqual(starts, sorted(starts))
                if bucket == "week":
                    self.assertTrue(all(d.weekday() == 0 for d in starts))
                    self.assertTrue(all((b - a).days == 7 for a, b in zip(starts, starts[1:])))
                else:
                    self.assertTrue(all(d.day == 1 for d in starts))
                    self.assertTrue(
                        all(
                            (b.year * 12 + b.month) - (a.year * 12 + a.month) == 1
                            for a, b in zip(starts, starts[1:])
                        )
                    )
                # The axis covers the first and last timed event and has no empty edge bucket.
                self.assertLessEqual(starts[0].isoformat(), hist["firstTs"][:10])
                self.assertLessEqual(starts[-1].isoformat(), hist["lastTs"][:10])
                self.assertGreater(sum(hist["providers"][f][0] for f in providers), 0)
                self.assertGreater(sum(hist["providers"][f][-1] for f in providers), 0)

                # Identity 1: every event is in a provider bucket or in the untimed bin.
                self.assertEqual(hist["totalEvents"], corpus_events)
                self.assertEqual(sum(hist["untimed"]["providers"].values()), hist["untimed"]["total"])
                self.assertEqual(
                    sum(hist["providerTotals"].values()) + hist["untimed"]["total"],
                    hist["totalEvents"],
                )
                self.assertEqual(
                    hist["maxBucketCount"],
                    max(max(hist["providers"][fam]) for fam in providers),
                )

                # Identity 2: the seven kinds plus the remainder cover the whole corpus.
                self.assertEqual(
                    [k["id"] for k in hist["kinds"]],
                    ["prompts", "replies", "reasoning", "toolCalls", "toolResults", "system", "meta"],
                )
                self.assertEqual(
                    [k["label"] for k in hist["kinds"]],
                    ["Prompts", "Replies", "Reasoning", "Tool calls", "Tool results", "System", "Meta"],
                )
                self.assertEqual(
                    sum(k["count"] for k in hist["kinds"]) + hist["otherKinds"]["count"],
                    corpus_events,
                )
                self.assertLessEqual(len(hist["otherKinds"]["values"]), 12)
                self.assertLessEqual(
                    sum(v["count"] for v in hist["otherKinds"]["values"]),
                    hist["otherKinds"]["count"],
                )

            week, month = by_bucket["week"], by_bucket["month"]
            self.assertEqual(week["providerTotals"], month["providerTotals"])
            self.assertEqual(week["untimed"], month["untimed"])
            self.assertEqual(week["kinds"], month["kinds"])
            self.assertGreater(len(week["bucketStarts"]), len(month["bucketStarts"]))

            # Untimed count and kind counts agree with direct warehouse queries.
            cur = eng.cursor()
            self.assertEqual(
                week["untimed"]["total"],
                int(cur.execute("SELECT count(*) FROM events WHERE ts_utc IS NULL").fetchone()[0]),
            )
            kind_counts = {k["id"]: k["count"] for k in week["kinds"]}
            self.assertEqual(
                kind_counts["prompts"],
                eng.query_events({"kind": ["message"], "role": ["user"], "limit": ["1"]})["total"],
            )
            self.assertEqual(
                kind_counts["toolResults"],
                eng.query_events({"kind": ["tool_result"], "limit": ["1"]})["total"],
            )
            self.assertEqual(
                kind_counts["system"],
                eng.query_events(
                    {"kind": ["system_prompt", "context_injection", "compaction_summary"], "limit": ["1"]}
                )["total"],
            )
            # One provider total agrees with a direct product-level count of timed events.
            hermes_timed = int(
                cur.execute(
                    "SELECT count(*) FROM events WHERE ts_utc IS NOT NULL AND lower(product) IN ('hermes', 'openclaw')"
                ).fetchone()[0]
            )
            self.assertEqual(week["providerTotals"]["hermes"], hermes_timed)

            # Second call for the same bucket comes from the cache with the same numbers.
            again = eng.get_events_histogram({"bucket": ["week"]})
            self.assertTrue(again["cached"])
            self.assertEqual(again["providers"], week["providers"])
            self.assertEqual(again["generatedAt"], week["generatedAt"])

            # kind scope: series and untimed bin cover only prompts, on the same axis.
            prompts = eng.get_events_histogram({"bucket": ["week"], "kind": ["prompts"]})
            self.assertEqual(prompts["kind"], "prompts")
            self.assertEqual(prompts["totalEvents"], kind_counts["prompts"])
            self.assertEqual(
                sum(prompts["providerTotals"].values()) + prompts["untimed"]["total"],
                kind_counts["prompts"],
            )
            self.assertEqual(prompts["bucketStarts"], week["bucketStarts"])
            self.assertEqual(prompts["kinds"], week["kinds"])
            for fam in providers:
                self.assertTrue(
                    all(p <= w for p, w in zip(prompts["providers"][fam], week["providers"][fam])),
                    fam,
                )

            # Invalid params report a 400 and never fall back to a default.
            self.assertEqual(eng.get_events_histogram({"bucket": ["day"]})["status"], 400)
            self.assertEqual(eng.get_events_histogram({"kind": ["thinking"]})["status"], 400)

    def test_http_events_histogram_route(self) -> None:
        if not server.DEFAULT_DB.exists():
            self.skipTest("Live corpus.duckdb not present")
        with tempfile.TemporaryDirectory() as tmp:
            eng = server.CorpusEngine(
                db_path=server.DEFAULT_DB,
                labels_dir=server.DEFAULT_LABELS_DIR,
                benchmark_dir=server.DEFAULT_BENCHMARK_DIR,
                notes_db=Path(tmp) / "histogramHttpNotes.sqlite",
            )
            from studio import rlvrEngine as _re6
            from studio import studioEngine as _se
            httpd = ThreadingHTTPServer(
                ("127.0.0.1", 0),
                server.make_handler(
                    eng,
                    server.DEFAULT_DIST_DIR,
                    teamup_service=teamupApi.TeamupApiService(),
                    studio_service=_se.StudioService(
                        corpus_engine=eng,
                        store=_se.StudioStore(
                            db_path=Path(tmp) / "testStudio.sqlite",
                            active_release_path=Path(tmp) / "testActiveRelease.json",
                        ),
                    ),
                    rlvr_service=_re6.RlvrService(
                        db_path=Path(tmp) / "testStudio.sqlite",
                        packages_dir=Path(tmp) / "pkgs",
                        keys_dir=Path(tmp) / "keys",
                    ),
                ),
            )
            port = httpd.server_address[1]
            threading.Thread(target=httpd.serve_forever, daemon=True).start()

            def get_json(path: str) -> tuple[int, dict]:
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
                try:
                    conn.request("GET", path)
                    resp = conn.getresponse()
                    return resp.status, json.loads(resp.read().decode("utf-8"))
                finally:
                    conn.close()

            try:
                status, first = get_json("/api/events/histogram")
                self.assertEqual(status, 200)
                self.assertEqual(
                    set(first.keys()),
                    {
                        "bucket", "scope", "kind", "bucketStarts", "providers", "providerTotals",
                        "maxBucketCount", "untimed", "kinds", "otherKinds", "totalEvents",
                        "firstTs", "lastTs", "cached", "generatedAt", "queryMs",
                    },
                )
                self.assertEqual(first["bucket"], "week")
                self.assertIsNone(first["kind"])
                self.assertFalse(first["cached"])
                self.assertEqual(
                    sorted(first["providers"].keys()),
                    ["claude", "codex", "gemini", "hermes", "other"],
                )
                self.assertEqual(set(first["untimed"].keys()), {"total", "providers"})
                self.assertEqual(set(first["otherKinds"].keys()), {"count", "values"})
                self.assertEqual(len(first["kinds"]), 7)
                self.assertGreater(first["totalEvents"], 3_000_000)

                status, second = get_json("/api/events/histogram?bucket=week")
                self.assertEqual(status, 200)
                self.assertTrue(second["cached"])
                self.assertEqual(second["providers"], first["providers"])
                self.assertEqual(second["totalEvents"], first["totalEvents"])

                status, month = get_json("/api/events/histogram?bucket=month&kind=toolCalls")
                self.assertEqual(status, 200)
                self.assertEqual(month["bucket"], "month")
                self.assertEqual(month["kind"], "toolCalls")
                tool_calls = next(k["count"] for k in month["kinds"] if k["id"] == "toolCalls")
                self.assertEqual(month["totalEvents"], tool_calls)

                # The plain events list route is unchanged by the new sibling route.
                status, events = get_json("/api/events?limit=1")
                self.assertEqual(status, 200)
                self.assertEqual(events["total"], first["totalEvents"])

                status, bad_bucket = get_json("/api/events/histogram?bucket=day")
                self.assertEqual(status, 400)
                self.assertIn("bucket", bad_bucket["error"])
                status, bad_kind = get_json("/api/events/histogram?kind=secrets")
                self.assertEqual(status, 400)
                self.assertIn("kind", bad_kind["error"])
                status, bad_scope = get_json("/api/events/histogram?scope=unknown_scope")
                self.assertEqual(status, 400)
                self.assertIn("scope", bad_scope["error"])

                # UTC half-open date brush on the final weekly bucket must reconcile exactly with the histogram.
                last_week_start = first["bucketStarts"][-1]
                last_week_end = (date.fromisoformat(last_week_start) + timedelta(days=6)).isoformat()
                hist_last_week = sum(first["providers"][fam][-1] for fam in server.HISTOGRAM_PROVIDERS)
                status, week_events = get_json(
                    f"/api/events?dateFrom={last_week_start}&dateTo={last_week_end}&limit=1"
                )
                self.assertEqual(status, 200)
                self.assertEqual(week_events["total"], hist_last_week)

                # all_decisions must apply date bounds to both list queries and batch ID resolution.
                status, future_dec = get_json(
                    "/api/messages?scope=all_decisions&dateFrom=2027-01-01&dateTo=2027-01-02&limit=1"
                )
                self.assertEqual(status, 200)
                self.assertEqual(future_dec["total"], 0)
                self.assertEqual(
                    eng.resolve_matching_ids(
                        "messages",
                        {"scope": ["all_decisions"], "dateFrom": ["2027-01-01"], "dateTo": ["2027-01-02"]},
                    ),
                    {"total": 0, "ids": [], "truncated": False},
                )

                # Prompts histogram scopes must match the exact active table populations.
                for scope in ("human_messages", "all_decisions"):
                    status, sc_hist = get_json(f"/api/events/histogram?bucket=week&scope={scope}")
                    self.assertEqual(status, 200)
                    self.assertEqual(sc_hist["scope"], scope)
                    status, sc_msgs = get_json(f"/api/messages?scope={scope}&limit=1")
                    self.assertEqual(status, 200)
                    self.assertEqual(sc_hist["totalEvents"], sc_msgs["total"])
            finally:
                httpd.shutdown()
                httpd.server_close()


if __name__ == "__main__":
    unittest.main()
