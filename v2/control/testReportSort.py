"""Unit tests for Release 3 deterministic sortReport, TaskRepetitionStore, sequence cursors, and Decision Cards."""

from __future__ import annotations

import importlib.util
import json
import sys
import tempfile
import unittest
from pathlib import Path

V2_ROOT = Path(__file__).resolve().parent.parent
if str(V2_ROOT) not in sys.path:
    sys.path.insert(0, str(V2_ROOT))

from control import reportSort  # noqa: E402
from control.interveneController import InterveneController  # noqa: E402
from inspector import liveSessionsApi  # noqa: E402

BOARD_PY = Path("/Users/example/projects/active/agentOS/tools/teamup/board.py")


def _load_board():
    spec = importlib.util.spec_from_file_location("_test_r3_board", str(BOARD_PY))
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestRelease3SortRepetitionAndDecisionCards(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory(prefix="tf_r3_sort_test_")
        self.tmp = Path(self.tmp_dir.name)
        self.teamup_dir = self.tmp / ".teamup"
        self.teamup_dir.mkdir(parents=True)
        self.board_path = self.teamup_dir / "board.sqlite"
        self.board_mod = _load_board()

    def tearDown(self) -> None:
        self.tmp_dir.cleanup()

    def test_sort_board_report_deterministic_priority_order(self) -> None:
        # 1. outcome_unknown outranks blocking, disagreement, repetition, and still-moving
        d1 = reportSort.sort_board_report({
            "outcomeUnknownCount": 1,
            "blockingCount": 2,
            "disagreementCount": 1,
            "repetitionCount": 1,
            "runningParticipantsCount": 2,
        })
        self.assertEqual(d1["rule"], "rule:outcome-unknown-intervention")
        self.assertEqual(d1["whoseTurn"], "human")
        self.assertTrue(d1["needsHumanNow"])

        # 2. still-moving keeps agent's turn when nothing blocks
        d2 = reportSort.sort_board_report({"runningParticipantsCount": 1, "unseenChangesCount": 4})
        self.assertEqual(d2["rule"], "rule:still-moving")
        self.assertEqual(d2["whoseTurn"], "agent")
        self.assertFalse(d2["needsHumanNow"])
        self.assertTrue(d2["continuesAutonomously"])

        # 3. repetition threshold surfaces to human even if agent is still moving
        d3 = reportSort.sort_board_report({"repetitionCount": 1, "runningParticipantsCount": 1})
        self.assertEqual(d3["rule"], "rule:repeated-failure")
        self.assertEqual(d3["whoseTurn"], "human")
        self.assertTrue(d3["needsHumanNow"])

        # 4. caught-up when all zero
        d4 = reportSort.sort_board_report({})
        self.assertEqual(d4["rule"], "rule:caught-up")
        self.assertEqual(d4["whoseTurn"], "nobody")

    def test_tool_repetition_thresholds_3_failing_and_10_working_plus_guidance_reset(self) -> None:
        # Build a JSONL transcript with:
        #  - 3 identical failing Bash calls -> triggers notice with first/latest call links
        #  - 9 identical working Read calls -> does NOT trigger (< 10)
        #  - 10th identical working Read call -> triggers worked repetition notice
        #  - intervening human guidance resets streak!
        ev_file = self.tmp / "events.jsonl"
        lines: list[str] = []
        for i in range(1, 4):
            lines.append(json.dumps({
                "type": "item.completed",
                "timestamp": f"2026-12-13T20:00:0{i}Z",
                "item": {
                    "id": f"fail_{i}",
                    "type": "command_execution",
                    "command": "pytest v2/broken.py",
                    "exit_code": 1,
                    "aggregated_output": "AssertionError: boom",
                },
            }))
        # 2 failing calls followed by guidance followed by 2 more failing calls -> must NOT fire (reset!)
        for i in range(1, 3):
            lines.append(json.dumps({
                "type": "assistant",
                "message": {"role": "assistant", "content": [{"type": "tool_use", "id": f"r_before_{i}", "name": "Bash", "input": {"command": "flake"}}]},
            }))
            lines.append(json.dumps({
                "type": "user",
                "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": f"r_before_{i}", "is_error": True, "content": "err"}]},
            }))
        lines.append(json.dumps({"type": "user", "message": {"role": "user", "content": "Try another flag."}}))
        for i in range(1, 3):
            lines.append(json.dumps({
                "type": "assistant",
                "message": {"role": "assistant", "content": [{"type": "tool_use", "id": f"r_after_{i}", "name": "Bash", "input": {"command": "flake"}}]},
            }))
            lines.append(json.dumps({
                "type": "user",
                "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": f"r_after_{i}", "is_error": True, "content": "err"}]},
            }))
        # 10 identical working Read calls -> fires at 10
        for i in range(1, 11):
            lines.append(json.dumps({
                "type": "assistant",
                "message": {"role": "assistant", "content": [{"type": "tool_use", "id": f"ok_{i}", "name": "Read", "input": {"file_path": "README.md"}}]},
            }))
            lines.append(json.dumps({
                "type": "user",
                "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": f"ok_{i}", "is_error": False, "content": "same bytes"}]},
            }))
        ev_file.write_text("\n".join(lines) + "\n", encoding="utf-8")

        notices = reportSort.scan_jsonl_repetitions(ev_file, scope_id="test-scope", launch_name="launch-r3")
        by_tool = {n["toolName"]: n for n in notices}
        self.assertEqual(set(by_tool.keys()), {"command_execution", "Read"})

        fail_n = by_tool["command_execution"]
        self.assertEqual(fail_n["outcome"], "failed")
        self.assertEqual(fail_n["count"], 3)
        self.assertEqual(fail_n["threshold"], 3)
        self.assertEqual(fail_n["first"]["callId"], "fail_1")
        self.assertEqual(fail_n["latest"]["callId"], "fail_3")
        self.assertEqual(fail_n["first"]["lineNo"], 1)
        self.assertEqual(fail_n["latest"]["lineNo"], 3)

        ok_n = by_tool["Read"]
        self.assertEqual(ok_n["outcome"], "worked")
        self.assertEqual(ok_n["count"], 10)
        self.assertEqual(ok_n["threshold"], 10)
        self.assertEqual(ok_n["first"]["callId"], "ok_1")
        self.assertEqual(ok_n["latest"]["callId"], "ok_10")

    def test_sequence_cursor_prevents_timestamp_race_and_decision_card_enforces_consent_and_stale_checks(self) -> None:
        conn = self.board_mod.connect(self.board_path)
        try:
            with self.board_mod.write_tx(conn):
                conn.execute("INSERT INTO agents (name, provider, registered_ts) VALUES ('claude', 'claude', '2026-12-13T00:00:00Z')")
                conn.execute("INSERT INTO agents (name, provider, registered_ts) VALUES ('darrell', 'human', '2026-12-13T00:00:00Z')")
            q_msg, _ = self.board_mod.insert_message(
                conn, "claude", "darrell", "r3", "question", "Approve host-only card design?", [], None
            )
            self.board_mod.upsert_team_participant(
                conn, participant_id="p-codex", run_id="run-r3", provider="codex", role="Auditor", status="running"
            )
        finally:
            conn.close()

        ctrl = InterveneController(board_loader=lambda: self.board_mod)
        slv1 = ctrl.compute_since_last_visit(board_path=self.board_path, root_id="root-r3")
        self.assertEqual(slv1["sortDecision"]["rule"], "rule:blocking-decision")
        self.assertEqual(len(slv1["fiveQuestions"]["continuesAutonomously"]), 1)
        self.assertEqual(len(slv1["decisionCards"]), 1)
        card = slv1["decisionCards"][0]
        # Effect actions are strictly withheld from bridgeActionIds (`bridgeActions.ts` rule)
        self.assertIn("open_trace", card["bridgeActionIds"])
        self.assertNotIn("resolve_decision", card["bridgeActionIds"])
        self.assertNotIn("defer_card", card["bridgeActionIds"])

        # 1. Agent bridge attempting host-effect action -> 403 consent_rejected + logged in card_observations!
        rej_consent = ctrl.execute_decision_card_action(
            board_path=self.board_path,
            root_id="root-r3",
            card_id=card["cardId"],
            lifecycle_id=card["lifecycleId"],
            offer_id=card["offerId"],
            action_id="resolve_decision",
            action_origin="agent_bridge",
        )
        self.assertFalse(rej_consent["ok"])
        self.assertEqual(rej_consent["status"], 403)
        self.assertEqual(rej_consent["code"], "consent_rejected")
        self.assertEqual(rej_consent["observation"]["outcome"], "consent_rejected")

        # Note: logging consent_rejected bumped board_revisions, so the previous offerId is now stale!
        rej_stale = ctrl.execute_decision_card_action(
            board_path=self.board_path,
            root_id="root-r3",
            card_id=card["cardId"],
            lifecycle_id=card["lifecycleId"],
            offer_id=card["offerId"],
            action_id="resolve_decision",
            action_origin="host_chrome",
        )
        self.assertFalse(rej_stale["ok"])
        self.assertEqual(rej_stale["status"], 409)
        self.assertEqual(rej_stale["code"], "stale_card_offer")
        self.assertEqual(rej_stale["observation"]["outcome"], "stale_rejected")

        # 2. Refresh card and execute valid host_chrome resolve_decision -> closes question + logs accepted!
        slv2 = ctrl.compute_since_last_visit(board_path=self.board_path, root_id="root-r3")
        fresh_card = slv2["decisionCards"][0]
        accepted = ctrl.execute_decision_card_action(
            board_path=self.board_path,
            root_id="root-r3",
            card_id=fresh_card["cardId"],
            lifecycle_id=fresh_card["lifecycleId"],
            offer_id=fresh_card["offerId"],
            action_id="resolve_decision",
            action_origin="host_chrome",
            note="Approved in host header.",
        )
        self.assertTrue(accepted["ok"], accepted)
        self.assertEqual(accepted["observation"]["outcome"], "accepted")
        self.assertEqual(len(accepted["sinceLastVisit"]["blockingDecisions"]), 0)
        self.assertEqual(accepted["sinceLastVisit"]["sortDecision"]["rule"], "rule:still-moving")

        # 3. Monotonic sequence ack catches up ONLY to the acknowledged seq (new same-second finding still shows as unseen!)
        ack_seq = accepted["sinceLastVisit"]["cursor"]["latestRevisionSeq"]
        ctrl.ack_since_last_visit(
            board_path=self.board_path,
            root_id="root-r3",
            last_message_id=accepted["sinceLastVisit"]["cursor"]["latestMessageId"],
            last_revision_seq=ack_seq,
        )
        slv_caught = ctrl.compute_since_last_visit(board_path=self.board_path, root_id="root-r3")
        self.assertEqual(slv_caught["fiveQuestions"]["whatChanged"]["total"], 0)

        conn2 = self.board_mod.connect(self.board_path)
        try:
            self.board_mod.add_finding(conn2, "r3", "same-sec-bug", "P2", "a.py:1", "Added in same wall second", "claude")
        finally:
            conn2.close()
        slv_after = ctrl.compute_since_last_visit(board_path=self.board_path, root_id="root-r3")
        self.assertEqual(slv_after["fiveQuestions"]["whatChanged"]["findings"], 1)
        self.assertGreater(slv_after["cursor"]["latestRevisionSeq"], ack_seq)

    def test_build_return_digest_uses_deterministic_sort_and_surfaces_repeated_failures(self) -> None:
        fail_log = self.tmp / "live_fail.jsonl"
        rows = [
            json.dumps({
                "type": "item.completed",
                "item": {"id": f"c{i}", "type": "command_execution", "command": "npm test", "exit_code": 2, "aggregated_output": "FAIL"},
            })
            for i in range(1, 4)
        ]
        fail_log.write_text("\n".join(rows) + "\n", encoding="utf-8")

        digest = liveSessionsApi.build_return_digest(
            sessions_payload={
                "sessions": [
                    {
                        "id": "live-1",
                        "provider": "codex",
                        "product": "codex",
                        "sessionId": "sess-fail",
                        "label": "Repeated test command",
                        "model": "gpt-6.3-astra",
                        "state": "live",
                        "ageSec": 12.0,
                        "lastKind": "tool_result",
                        "lastPreview": "FAIL",
                        "path": str(fail_log),
                        "terminal": {"agentState": "running"},
                    },
                    {
                        "id": "live-2",
                        "provider": "claude",
                        "product": "claudeCode",
                        "sessionId": "sess-moving",
                        "label": "Response in progress",
                        "model": "claude-fable-5-2",
                        "state": "live",
                        "ageSec": 4.0,
                        "lastKind": "thinking",
                        "lastPreview": "Analyzing...",
                        "terminal": {"agentState": "running"},
                    },
                ]
            },
            telemetry_db=self.tmp / "nonexistent.sqlite",
        )
        self.assertTrue(digest["ok"])
        self.assertEqual(digest["readyCount"], 1)
        self.assertEqual(digest["readyTurns"][0]["id"], "live-1")
        self.assertEqual(digest["readyTurns"][0]["sortRule"], "rule:repeated-failure")
        self.assertEqual(len(digest["repeatedFailures"]), 1)
        self.assertEqual(digest["repeatedFailures"][0]["first"]["callId"], "c1")
        self.assertEqual(digest["repeatedFailures"][0]["latest"]["callId"], "c3")
        self.assertEqual(digest["continuingCount"], 1)
        self.assertEqual(digest["continuingAutonomously"][0]["id"], "live-2")


if __name__ == "__main__":
    unittest.main()
