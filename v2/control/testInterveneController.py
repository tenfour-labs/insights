"""Phase 3B failure-drill tests for CodexAppServerClient, InterveneController, and Since-Last-Visit."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path
from typing import Any

V2_ROOT = Path(__file__).resolve().parent.parent
if str(V2_ROOT) not in sys.path:
    sys.path.insert(0, str(V2_ROOT))

from control.interveneController import (  # noqa: E402
    CodexAppServerClient,
    CodexProtocolError,
    InterveneController,
    InterventionError,
    verify_macos_process_lease,
)

BOARD_PY = Path("/Users/example/projects/active/agentOS/tools/teamup/board.py")


def _load_board() -> Any:
    spec = importlib.util.spec_from_file_location("_test_phase3b_board", str(BOARD_PY))
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


MOCK_APP_SERVER_SCRIPT = textwrap.dedent(
    """
    import json, os, sys

    mode = sys.argv[1] if len(sys.argv) > 1 else "happy"
    active_turn = "turn_live_01"
    thread_id = "01a26b-test-thread"

    def send(obj):
        sys.stdout.write(json.dumps(obj) + "\\n")
        sys.stdout.flush()

    for raw in sys.stdin:
        raw = raw.strip()
        if not raw:
            continue
        msg = json.loads(raw)
        rid = msg.get("id")
        method = msg.get("method")
        params = msg.get("params") or {}

        if method == "initialize":
            send({"jsonrpc": "2.0", "id": rid, "result": {"serverInfo": {"name": "mock-codex", "version": "0.177.1"}}})
            if mode == "approval_pending":
                send({
                    "jsonrpc": "2.0",
                    "id": 9001,
                    "method": "item/commandExecution/requestApproval",
                    "params": {"threadId": thread_id, "turnId": active_turn, "command": "rm -rf /tmp/x"},
                })
            elif mode == "turn_advanced":
                send({
                    "jsonrpc": "2.0",
                    "method": "turn/started",
                    "params": {"threadId": thread_id, "turnId": "turn_live_02"},
                })
            continue

        if method == "initialized":
            continue

        if method == "thread/resume":
            if mode == "resume_fail":
                send({"jsonrpc": "2.0", "id": rid, "error": {"code": -32004, "message": "Thread not found"}})
            else:
                send({
                    "jsonrpc": "2.0",
                    "id": rid,
                    "result": {
                        "threadId": params.get("threadId"),
                        "sandbox": params.get("sandbox"),
                        "approvalPolicy": params.get("approvalPolicy"),
                    },
                })
            continue

        if method == "turn/steer":
            if mode == "drop_after_read":
                # Drop transport after receiving request before sending receipt -> outcome_unknown!
                os._exit(0)
            exp = params.get("expectedTurnId")
            if mode == "stale_turn_rpc" or exp != active_turn:
                send({
                    "jsonrpc": "2.0",
                    "id": rid,
                    "error": {"code": -32602, "message": f"expectedTurnId mismatch: expected {exp}, active {active_turn}"},
                })
            else:
                send({"jsonrpc": "2.0", "id": rid, "result": {"turnId": active_turn}})
            continue

        if method == "turn/interrupt":
            send({"jsonrpc": "2.0", "id": rid, "result": {}})
            continue
    """
).strip()


class InterveneControllerFailureDrillsTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory(prefix="tf_intervene_test_")
        self.tmp = Path(self.tmp_dir.name)
        self.teamup_dir = self.tmp / ".teamup"
        self.teamup_dir.mkdir(parents=True)
        self.board_path = self.teamup_dir / "board.sqlite"
        self.mock_script = self.tmp / "mock_codex_app_server.py"
        self.mock_script.write_text(MOCK_APP_SERVER_SCRIPT + "\n", encoding="utf-8")
        self.board_mod = _load_board()
        self.clients: list[CodexAppServerClient] = []

    def tearDown(self) -> None:
        for c in self.clients:
            c.close()
        self.tmp_dir.cleanup()

    def _spawn_mock_client(self, mode: str, *, sandbox: str = "read-only", approval_policy: str = "on-request") -> CodexAppServerClient:
        client = CodexAppServerClient(
            command=[sys.executable, str(self.mock_script), mode],
            cwd=self.tmp,
            sandbox=sandbox,
            approval_policy=approval_policy,
            request_timeout_s=3.0,
        )
        client.start()
        self.clients.append(client)
        # Allow immediate post-init notifications to arrive
        if mode in ("approval_pending", "turn_advanced"):
            time.sleep(0.12)
        return client

    def test_macos_process_lease_verifies_current_pid_and_rejects_mismatched_start(self) -> None:
        lease = verify_macos_process_lease(os.getpid())
        self.assertTrue(lease["alive"])
        self.assertTrue(lease["lstart"])
        self.assertTrue(lease["matchesLease"])

        same = verify_macos_process_lease(os.getpid(), expected_lstart=lease["lstart"])
        self.assertTrue(same["matchesLease"])

        wrong = verify_macos_process_lease(os.getpid(), expected_lstart="Thu Jan  1 00:00:00 1970")
        self.assertTrue(wrong["alive"])
        self.assertFalse(wrong["matchesLease"])

        dead = verify_macos_process_lease(99999999)
        self.assertFalse(dead["alive"])

    def test_codex_client_honors_sandbox_policy_and_surfaces_resume_error_visibly(self) -> None:
        c_ok = self._spawn_mock_client("happy", sandbox="workspace-write", approval_policy="on-request")
        res = c_ok.resume_thread("01a26b-test-thread")
        self.assertEqual(res["sandbox"], "workspace-write")
        self.assertEqual(res["approvalPolicy"], "on-request")

        c_fail = self._spawn_mock_client("resume_fail")
        with self.assertRaises(CodexProtocolError) as ctx:
            c_fail.resume_thread("01a26b-missing")
        self.assertIn("Thread not found", str(ctx.exception))

    def test_drill_1_happy_path_turn_steer_records_receipt_anchor_orchestrator_notice_and_steered_flag(self) -> None:
        client = self._spawn_mock_client("happy")
        ctrl = InterveneController(
            board_loader=lambda: self.board_mod,
            codex_client_resolver=lambda _sid: client,
            terminal_frame_checker=lambda _a, _p, _g: {"ok": True, "stale": False, "paneGeneration": "gen-1", "text": "Running tests..."},
        )
        res = ctrl.execute_steer(
            board_path=self.board_path,
            teamup_dir=self.teamup_dir,
            root_id="root-happy",
            run_id="run-happy-1",
            correction_text="Focus on liveTailer event parity before touching CSS.",
            target_mode="turn_steer",
            provider="codex",
            participant_id="part-codex-1",
            launch_id="launch-codex-1",
            provider_session_id="01a26b-test-thread",
            expected_turn_id="turn_live_01",
            pane_id="pane-1",
            pane_generation="gen-1",
            raw_locator="20261212-codex/events.jsonl#L42",
            quoted_excerpt="Reasoning step 42: considering CSS refactor first.",
            event_seq=42,
            orchestrator="claude",
        )
        self.assertTrue(res["ok"], res)
        iv = res["intervention"]
        self.assertEqual(iv["state"], "accepted_by_turn")
        self.assertTrue(iv["steered"])
        self.assertEqual(iv["claim_generation"], 3)
        self.assertEqual(iv["receipt"]["turnId"], "turn_live_01")
        self.assertEqual(iv["receipt"]["method"], "turn/steer")
        self.assertIsNotNone(res["anchor"])
        self.assertEqual(res["anchor"]["quoted_excerpt"], "Reasoning step 42: considering CSS refactor first.")
        self.assertIsNotNone(res["boardMessage"])
        self.assertIsNotNone(res["orchestratorNotice"])
        self.assertEqual(res["orchestratorNotice"]["recipient"], "claude")
        self.assertIn("[STEERED]", res["orchestratorNotice"]["body"])
        self.assertEqual(iv["board_message_id"], res["boardMessage"]["id"])
        self.assertEqual(iv["orchestrator_notice_msg_id"], res["orchestratorNotice"]["id"])
        self.assertEqual(iv["anchor_id"], res["anchor"]["anchor_id"])

    def test_drill_2_stale_expected_turn_id_blocked_both_locally_and_at_rpc(self) -> None:
        # 2a: Client already observed turn/started for turn_live_02 -> local stale rejection
        c_adv = self._spawn_mock_client("turn_advanced")
        ctrl_adv = InterveneController(board_loader=lambda: self.board_mod, codex_client_resolver=lambda _: c_adv)
        res_local = ctrl_adv.execute_steer(
            board_path=self.board_path,
            teamup_dir=self.teamup_dir,
            root_id="root-stale",
            run_id="run-stale-1",
            correction_text="Do not touch this stale turn.",
            target_mode="turn_steer",
            provider="codex",
            launch_id="launch-1",
            provider_session_id="01a26b-test-thread",
            expected_turn_id="turn_live_01",
        )
        self.assertFalse(res_local["ok"])
        self.assertEqual(res_local["status"], 409)
        self.assertEqual(res_local["code"], "stale_expected_turn_id")
        self.assertEqual(res_local["intervention"]["state"], "rejected")
        self.assertFalse(res_local["intervention"]["steered"])

        # 2b: Server-side RPC rejection on stale expectedTurnId
        c_rpc = self._spawn_mock_client("stale_turn_rpc")
        ctrl_rpc = InterveneController(board_loader=lambda: self.board_mod, codex_client_resolver=lambda _: c_rpc)
        res_rpc = ctrl_rpc.execute_steer(
            board_path=self.board_path,
            teamup_dir=self.teamup_dir,
            root_id="root-stale",
            run_id="run-stale-2",
            correction_text="Server should reject stale turn.",
            target_mode="turn_steer",
            provider="codex",
            launch_id="launch-1",
            provider_session_id="01a26b-test-thread",
            expected_turn_id="turn_live_01",
        )
        self.assertFalse(res_rpc["ok"])
        self.assertEqual(res_rpc["status"], 409)
        self.assertEqual(res_rpc["intervention"]["state"], "rejected")
        self.assertIn("expectedTurnId mismatch", res_rpc["error"])

    def test_drill_3_reused_pane_generation_mismatch_is_blocked(self) -> None:
        client = self._spawn_mock_client("happy")
        ctrl = InterveneController(
            board_loader=lambda: self.board_mod,
            codex_client_resolver=lambda _: client,
            terminal_frame_checker=lambda _a, _p, _g: {
                "ok": False,
                "stale": True,
                "paneGeneration": "gen-99-reused",
                "error": "pane generation changed",
            },
        )
        res = ctrl.execute_steer(
            board_path=self.board_path,
            teamup_dir=self.teamup_dir,
            root_id="root-pane",
            run_id="run-pane-1",
            correction_text="Never steer into a reused pane.",
            target_mode="turn_steer",
            provider="codex",
            launch_id="launch-1",
            provider_session_id="01a26b-test-thread",
            expected_turn_id="turn_live_01",
            pane_id="pane-7",
            pane_generation="gen-1-original",
        )
        self.assertFalse(res["ok"])
        self.assertEqual(res["status"], 409)
        self.assertEqual(res["code"], "pane_generation_mismatch")
        self.assertEqual(res["intervention"]["state"], "rejected")
        self.assertFalse(res["intervention"]["steered"])

    def test_drill_4_pending_approval_prompt_blocks_steer_until_resolved(self) -> None:
        # 4a: Codex app-server pending approval request blocks turn/steer
        c_app = self._spawn_mock_client("approval_pending")
        self.assertEqual(len(c_app.pending_approvals("01a26b-test-thread")), 1)
        ctrl = InterveneController(board_loader=lambda: self.board_mod, codex_client_resolver=lambda _: c_app)
        res_blocked = ctrl.execute_steer(
            board_path=self.board_path,
            teamup_dir=self.teamup_dir,
            root_id="root-app",
            run_id="run-app-1",
            correction_text="Wait for approval resolution.",
            target_mode="turn_steer",
            provider="codex",
            launch_id="launch-1",
            provider_session_id="01a26b-test-thread",
            expected_turn_id="turn_live_01",
        )
        self.assertFalse(res_blocked["ok"])
        self.assertEqual(res_blocked["code"], "pending_approval_prompt")
        self.assertEqual(res_blocked["intervention"]["state"], "rejected")

        # 4b: Terminal frame showing interactive approval prompt also blocks steer
        c_ok = self._spawn_mock_client("happy")
        ctrl_term = InterveneController(
            board_loader=lambda: self.board_mod,
            codex_client_resolver=lambda _: c_ok,
            terminal_frame_checker=lambda _a, _p, _g: {
                "ok": True,
                "stale": False,
                "paneGeneration": "gen-1",
                "text": "Approve command execution? Allow once / Allow always [y/N]",
            },
        )
        res_term = ctrl_term.execute_steer(
            board_path=self.board_path,
            teamup_dir=self.teamup_dir,
            root_id="root-app",
            run_id="run-app-2",
            correction_text="Should block on terminal prompt.",
            target_mode="turn_steer",
            provider="codex",
            launch_id="launch-1",
            provider_session_id="01a26b-test-thread",
            expected_turn_id="turn_live_01",
            pane_id="pane-2",
            pane_generation="gen-1",
        )
        self.assertFalse(res_term["ok"])
        self.assertEqual(res_term["code"], "pending_approval_prompt")

    def test_drill_5_lost_receipt_marks_outcome_unknown_and_forbids_auto_retry(self) -> None:
        c_drop = self._spawn_mock_client("drop_after_read")
        ctrl = InterveneController(board_loader=lambda: self.board_mod, codex_client_resolver=lambda _: c_drop)
        res = ctrl.execute_steer(
            board_path=self.board_path,
            teamup_dir=self.teamup_dir,
            root_id="root-drop",
            run_id="run-drop-1",
            correction_text="Check outcome_unknown safety.",
            target_mode="turn_steer",
            provider="codex",
            launch_id="launch-1",
            provider_session_id="01a26b-test-thread",
            expected_turn_id="turn_live_01",
        )
        self.assertFalse(res["ok"])
        self.assertEqual(res["status"], 504)
        self.assertEqual(res["code"], "outcome_unknown")
        iv = res["intervention"]
        self.assertEqual(iv["state"], "outcome_unknown")
        self.assertFalse(iv["steered"])
        self.assertTrue(iv["receipt"].get("autoRetryForbidden"))

        # Strict guard: retrying an outcome_unknown intervention MUST raise 409!
        with self.assertRaises(InterventionError) as ctx:
            ctrl.retry_intervention(self.board_path, iv["intervention_id"])
        self.assertEqual(ctx.exception.status, 409)
        self.assertEqual(ctx.exception.code, "outcome_unknown_no_auto_retry")

    def test_drill_6_unbound_event_blocked_and_next_turn_queue_plus_since_last_visit(self) -> None:
        ctrl = InterveneController(board_loader=lambda: self.board_mod)
        # Unbound event MUST be blocked before touching board or provider
        with self.assertRaises(InterventionError) as ctx:
            ctrl.execute_steer(
                board_path=self.board_path,
                teamup_dir=self.teamup_dir,
                root_id="root-unbound",
                run_id="run-u-1",
                correction_text="Cannot steer unbound event.",
                launch_id="unbound",
                event_unbound=True,
            )
        self.assertEqual(ctx.exception.status, 409)
        self.assertEqual(ctx.exception.code, "unbound_event_blocked")

        # Next-turn queue writes inbox file + commits board/anchor/orchestrator notice
        res_q = ctrl.execute_steer(
            board_path=self.board_path,
            teamup_dir=self.teamup_dir,
            root_id="root-q",
            run_id="run-q-1",
            correction_text="Queue this correction for Claude next turn.",
            target_mode="next_turn_queue",
            provider="claude",
            participant_id="part-claude-1",
            launch_id="launch-claude-1",
            raw_locator="claude-run/events.jsonl#L8",
            quoted_excerpt="Claude thinking block 8",
            orchestrator="claude",
        )
        self.assertTrue(res_q["ok"], res_q)
        self.assertEqual(res_q["intervention"]["state"], "queued_for_next_turn")
        self.assertEqual(res_q["intervention"]["delivery_stage"], "queued")
        # Honest 5-stage delivery: queueing is Stage 2 (queued), NOT Stage 3+ (accepted/steered).
        self.assertFalse(res_q["intervention"]["steered"])
        self.assertIn("[QUEUED]", res_q["boardMessage"]["body"])
        inbox_path = Path(res_q["intervention"]["receipt"]["inboxPath"])
        self.assertTrue(inbox_path.is_file())
        self.assertIn("Queue this correction for Claude next turn.", inbox_path.read_text(encoding="utf-8"))

        # Stage 4 + 5: reconcile_intervention_transcript verifies native Claude uuid/parentUuid -> handled!
        iid_q = res_q["intervention"]["intervention_id"]
        claude_transcript = self.tmp / "claude_native.jsonl"
        claude_transcript.write_text(
            json.dumps({
                "type": "user",
                "uuid": "cl-u-201",
                "parentUuid": "cl-u-200",
                "message": {"role": "user", "content": f"[INTERVENTION {iid_q}] Queue this correction for Claude next turn."},
            }) + "\n"
            + json.dumps({
                "type": "assistant",
                "uuid": "cl-a-202",
                "parentUuid": "cl-u-201",
                "message": {"role": "assistant", "content": [{"type": "text", "text": "Applied queued correction."}]},
            }) + "\n",
            encoding="utf-8",
        )
        rec_res = ctrl.reconcile_intervention_transcript(
            board_path=self.board_path,
            intervention_id=iid_q,
            transcript_path=claude_transcript,
            launch_id="launch-claude-next",
            reply_text="Applied queued correction.",
        )
        self.assertTrue(rec_res["ok"] and rec_res["verified"], rec_res)
        self.assertEqual(rec_res["intervention"]["state"], "handled")
        self.assertEqual(rec_res["intervention"]["delivery_stage"], "handled")
        self.assertTrue(rec_res["intervention"]["steered"])
        self.assertEqual(rec_res["intervention"]["transcript_entry_id"], "cl-u-201")
        self.assertEqual(rec_res["intervention"]["transcript_parent_id"], "cl-u-200")
        self.assertEqual(rec_res["intervention"]["handled_launch_id"], "launch-claude-next")

        # Add an open question + veto to test Since last visit digest
        conn = self.board_mod.connect(self.board_path)
        try:
            q_msg, _ = self.board_mod.insert_message(
                conn, "part-claude-1", "darrell", "decisions", "question",
                "Should we ship Codex App Server or Claude inbox first?", [], None,
            )
            self.board_mod.insert_message(
                conn, "part-claude-1", "all", "decisions", "veto",
                "Vetoing silent truncation.", [], int(q_msg["id"]),
            )
        finally:
            conn.close()

        digest = ctrl.compute_since_last_visit(board_path=self.board_path, root_id="root-q")
        self.assertTrue(digest["ok"])
        self.assertTrue(digest["hasUnseen"])
        self.assertEqual(len(digest["blockingDecisions"]), 1)
        self.assertEqual(len(digest["unresolvedDisagreements"]), 1)
        self.assertGreaterEqual(digest["changesSinceLastVisit"]["newMessagesCount"], 4)

        # Acknowledge cursor -> newMessagesCount drops to 0
        ack = ctrl.ack_since_last_visit(board_path=self.board_path, root_id="root-q")
        self.assertTrue(ack["ok"])
        digest_after = ctrl.compute_since_last_visit(board_path=self.board_path, root_id="root-q")
        self.assertEqual(digest_after["changesSinceLastVisit"]["newMessagesCount"], 0)
        # Blocking open question STILL surfaces until resolved!
        self.assertEqual(len(digest_after["blockingDecisions"]), 1)


if __name__ == "__main__":
    unittest.main()
