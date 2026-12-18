"""Phase 3B Live Intervene Controller, Fenced Outbox, and macOS Codex App Server Client.

Enforces truthful, fenced intervention delivery across multi-agent Teamup runs:
- Fenced outbox states in board.sqlite (`interventions` table):
  saved -> dispatched -> accepted_by_turn | queued_for_next_turn | observed | rejected | expired | outcome_unknown
- Strict preconditions before live dispatch:
  1. Unbound events are blocked (never steer an unattributed event).
  2. Stale `expectedTurnId` is blocked and marked `rejected`.
  3. Reused terminal pane / `paneGeneration` mismatch is blocked and marked `rejected`.
  4. Active pending approval prompt blocks live `turn/steer` until resolved.
  5. Transport loss after write yields `outcome_unknown` and strictly refuses automatic re-dispatch.
- Atomic board message + trace_anchor persistence + orchestrator notice + `steered` flag.
- Native macOS BSD `ps` PID/start-time lease verification (never Linux `/proc`).
- Quiet `Since last visit` digest and acknowledgement cursor.
"""

from __future__ import annotations

import hashlib
import json
import os
import queue
import re
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

CONTROL_DIR = Path(__file__).resolve().parent
V2_ROOT = CONTROL_DIR.parent
if str(V2_ROOT) not in sys.path:
    sys.path.insert(0, str(V2_ROOT))

from control import reportSort  # noqa: E402

ALLOWED_SANDBOX_MODES = frozenset({"read-only", "workspace-write", "danger-full-access"})
ALLOWED_APPROVAL_POLICIES = frozenset({"untrusted", "on-failure", "on-request", "never"})
APPROVAL_REQUEST_METHODS = frozenset(
    {
        "item/commandExecution/requestApproval",
        "item/fileChange/requestApproval",
        "applyPatchApproval",
        "execCommandApproval",
        "permissions/requestApproval",
    }
)
APPROVAL_TEXT_PATTERNS = (
    re.compile(r"\bapprove\b.*\b(command|patch|edit|tool)\b", re.I),
    re.compile(r"\ballow\s+(once|always|session)\b", re.I),
    re.compile(r"\[y/N\]|\(y/n\)|Press Enter to approve", re.I),
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class InterventionError(Exception):
    """Base error for Phase 3B intervention control."""

    def __init__(self, message: str, *, code: str = "intervention_error", status: int = 400) -> None:
        super().__init__(message)
        self.code = code
        self.status = status


class TurnSteerRejectedError(InterventionError):
    """Explicit provider rejection (e.g., stale expectedTurnId or pending approval)."""

    def __init__(self, message: str, *, code: str = "turn_steer_rejected", rpc_code: int | None = None) -> None:
        super().__init__(message, code=code, status=409)
        self.rpc_code = rpc_code


class TurnSteerOutcomeUnknownError(InterventionError):
    """Transport failed or timed out after write before receipt arrived. Never auto-retry."""

    def __init__(self, message: str, *, code: str = "outcome_unknown") -> None:
        super().__init__(message, code=code, status=504)


class CodexProtocolError(InterventionError):
    """Visible protocol or resume failure from Codex app-server (never silently falls back)."""

    def __init__(self, message: str, *, code: str = "codex_protocol_error", rpc_code: int | None = None) -> None:
        super().__init__(message, code=code, status=502)
        self.rpc_code = rpc_code


def verify_macos_process_lease(pid: int, expected_lstart: str | None = None) -> dict[str, Any]:
    """Verify a local PID is alive and matches its recorded start timestamp via macOS BSD `ps`."""
    if not isinstance(pid, int) or pid <= 0:
        return {"alive": False, "pid": pid, "lstart": None, "matchesLease": False}
    try:
        proc = subprocess.run(
            ["ps", "-p", str(pid), "-o", "lstart="],
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return {"alive": False, "pid": pid, "lstart": None, "matchesLease": False}
    lstart = (proc.stdout or "").strip()
    if proc.returncode != 0 or not lstart:
        return {"alive": False, "pid": pid, "lstart": None, "matchesLease": False}
    matches = True if not expected_lstart else (lstart == expected_lstart.strip())
    return {"alive": True, "pid": pid, "lstart": lstart, "matchesLease": matches}


class CodexAppServerClient:
    """Persistent macOS stdio JSON-RPC client for Codex 0.177+ `codex app-server`.

    Key guarantees:
    - Honors caller-selected sandbox and approval policy (never hardcodes danger-full-access/never).
    - Queues server-initiated approval prompts explicitly and blocks turn/steer while pending.
    - Surfaces thread/resume errors visibly (never silently starts a blank thread).
    - Distinguishes explicit RPC errors from post-write transport loss (`TurnSteerOutcomeUnknownError`).
    """

    def __init__(
        self,
        *,
        command: list[str] | None = None,
        cwd: Path | str | None = None,
        sandbox: str = "read-only",
        approval_policy: str = "on-request",
        request_timeout_s: float = 15.0,
        client_name: str = "tf-insights",
        client_version: str = "2.0.0",
    ) -> None:
        if sandbox not in ALLOWED_SANDBOX_MODES:
            raise ValueError(f"Unsupported sandbox mode: {sandbox!r}")
        if approval_policy not in ALLOWED_APPROVAL_POLICIES:
            raise ValueError(f"Unsupported approval policy: {approval_policy!r}")
        self.command = list(command) if command else ["codex", "app-server", "--listen", "stdio://"]
        self.cwd = str(Path(cwd).expanduser().resolve()) if cwd else None
        self.sandbox = sandbox
        self.approval_policy = approval_policy
        self.request_timeout_s = max(0.2, float(request_timeout_s))
        self.client_name = client_name
        self.client_version = client_version

        self._lock = threading.RLock()
        self._write_lock = threading.Lock()
        self._proc: subprocess.Popen[str] | None = None
        self._reader_thread: threading.Thread | None = None
        self._next_id = 0
        self._pending: dict[int, queue.Queue[dict[str, Any]]] = {}
        self._pending_approvals: dict[str, dict[str, Any]] = {}
        self._active_turn_by_thread: dict[str, str] = {}
        self._closed = False
        self._pid_lstart: str | None = None

    def start(self) -> dict[str, Any]:
        """Spawn the stdio JSON-RPC server process and run the `initialize` handshake."""
        with self._lock:
            if self._proc is not None and self._proc.poll() is None:
                return {"ok": True, "pid": self._proc.pid, "lstart": self._pid_lstart}
            self._closed = False
            self._proc = subprocess.Popen(
                self.command,
                cwd=self.cwd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                bufsize=1,
            )
            lease = verify_macos_process_lease(self._proc.pid)
            self._pid_lstart = lease.get("lstart")
            self._reader_thread = threading.Thread(
                target=self._read_loop,
                name=f"codex-appserver-reader-{self._proc.pid}",
                daemon=True,
            )
            self._reader_thread.start()

        init_res = self.request(
            "initialize",
            {
                "clientInfo": {
                    "name": self.client_name,
                    "title": "TF Insights",
                    "version": self.client_version,
                },
                "capabilities": {"experimentalApi": True},
            },
        )
        self.notify("initialized", {})
        return {"ok": True, "pid": self._proc.pid if self._proc else None, "lstart": self._pid_lstart, "init": init_res}

    def close(self) -> None:
        with self._lock:
            self._closed = True
            proc = self._proc
            self._proc = None
            pending_queues = list(self._pending.values())
            self._pending.clear()
        for q in pending_queues:
            q.put({"_transport_closed": True})
        if proc is not None:
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except OSError:
                        pass
            try:
                proc.terminate()
                proc.wait(timeout=2.0)
            except (OSError, subprocess.TimeoutExpired):
                try:
                    proc.kill()
                    proc.wait(timeout=1.0)
                except (OSError, subprocess.TimeoutExpired):
                    pass

    def _read_loop(self) -> None:
        proc = self._proc
        if proc is None or proc.stdout is None:
            return
        try:
            for raw_line in proc.stdout:
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(msg, dict):
                    continue
                self._dispatch_incoming(msg)
        finally:
            with self._lock:
                pending_queues = list(self._pending.values())
                self._pending.clear()
            for q in pending_queues:
                q.put({"_transport_closed": True})

    def _dispatch_incoming(self, msg: dict[str, Any]) -> None:
        # 1. Response to one of our JSON-RPC requests
        if "id" in msg and "method" not in msg:
            try:
                rid = int(msg["id"])
            except (TypeError, ValueError):
                return
            with self._lock:
                q = self._pending.pop(rid, None)
            if q is not None:
                q.put(msg)
            return

        method = str(msg.get("method") or "")
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}

        # 2. Server-initiated approval request (explicit queue, never auto-approved)
        if "id" in msg and method in APPROVAL_REQUEST_METHODS:
            req_key = str(msg["id"])
            thread_id = str(params.get("threadId") or params.get("conversationId") or "")
            with self._lock:
                self._pending_approvals[req_key] = {
                    "requestId": msg["id"],
                    "method": method,
                    "threadId": thread_id,
                    "turnId": params.get("turnId"),
                    "params": params,
                    "receivedAtUtc": _utc_now_iso(),
                }
            return

        # 3. Active turn lifecycle tracking notifications
        thread_id = str(params.get("threadId") or "")
        turn_obj = params.get("turn") if isinstance(params.get("turn"), dict) else {}
        turn_id = str(params.get("turnId") or turn_obj.get("id") or "")
        if method in ("turn/started", "item/started") and thread_id and turn_id:
            with self._lock:
                self._active_turn_by_thread[thread_id] = turn_id
        elif method in ("turn/completed", "turn/aborted") and thread_id:
            with self._lock:
                if not turn_id or self._active_turn_by_thread.get(thread_id) == turn_id:
                    self._active_turn_by_thread.pop(thread_id, None)

    def pending_approvals(self, thread_id: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            items = list(self._pending_approvals.values())
        if thread_id:
            return [a for a in items if not a.get("threadId") or a.get("threadId") == thread_id]
        return items

    def active_turn_id(self, thread_id: str) -> str | None:
        with self._lock:
            return self._active_turn_by_thread.get(thread_id)

    def resolve_approval(self, request_id: Any, decision: str = "decline") -> None:
        """Send an explicit operator approval decision (`accept`, `decline`, `cancel`) to the server."""
        req_key = str(request_id)
        with self._lock:
            self._pending_approvals.pop(req_key, None)
        self._send_raw({"jsonrpc": "2.0", "id": request_id, "result": {"decision": decision}})

    def _send_raw(self, payload: dict[str, Any]) -> None:
        proc = self._proc
        if proc is None or proc.stdin is None or proc.poll() is not None:
            raise CodexProtocolError("Codex app-server stdio transport is not running.")
        wire = json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n"
        with self._write_lock:
            try:
                proc.stdin.write(wire)
                proc.stdin.flush()
            except OSError as exc:
                raise CodexProtocolError(f"Failed writing to Codex app-server: {exc}") from exc

    def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        self._send_raw({"jsonrpc": "2.0", "method": method, "params": params or {}})

    def request(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        timeout_s: float | None = None,
        unknown_on_disconnect: bool = False,
    ) -> dict[str, Any]:
        with self._lock:
            self._next_id += 1
            rid = self._next_id
            resp_q: queue.Queue[dict[str, Any]] = queue.Queue(maxsize=1)
            self._pending[rid] = resp_q

        try:
            self._send_raw({"jsonrpc": "2.0", "id": rid, "method": method, "params": params or {}})
        except Exception:
            with self._lock:
                self._pending.pop(rid, None)
            raise

        wait_s = self.request_timeout_s if timeout_s is None else max(0.05, float(timeout_s))
        try:
            msg = resp_q.get(timeout=wait_s)
        except queue.Empty as exc:
            with self._lock:
                self._pending.pop(rid, None)
            if unknown_on_disconnect:
                raise TurnSteerOutcomeUnknownError(
                    f"Timed out after {wait_s:.1f}s waiting for {method} receipt; remote state unknown."
                ) from exc
            raise CodexProtocolError(f"Timed out waiting for {method} response after {wait_s:.1f}s.") from exc

        if msg.get("_transport_closed"):
            if unknown_on_disconnect:
                raise TurnSteerOutcomeUnknownError(
                    f"Codex app-server transport closed after sending {method} before receipt arrived."
                )
            raise CodexProtocolError(f"Codex app-server closed before replying to {method}.")

        if "error" in msg and msg["error"] is not None:
            err = msg["error"]
            err_msg = str(err.get("message") or err) if isinstance(err, dict) else str(err)
            err_code = int(err["code"]) if isinstance(err, dict) and isinstance(err.get("code"), int) else None
            if method == "turn/steer":
                raise TurnSteerRejectedError(err_msg, code="turn_steer_rpc_rejected", rpc_code=err_code)
            raise CodexProtocolError(f"{method} failed: {err_msg}", rpc_code=err_code)

        res = msg.get("result")
        return res if isinstance(res, dict) else {"result": res}

    def resume_thread(self, thread_id: str) -> dict[str, Any]:
        """Resume an existing thread visibly; raises CodexProtocolError instead of starting blank."""
        if not (thread_id or "").strip():
            raise CodexProtocolError("thread_id is required to resume a Codex thread.")
        return self.request(
            "thread/resume",
            {
                "threadId": thread_id,
                "sandbox": self.sandbox,
                "approvalPolicy": self.approval_policy,
            },
        )

    def turn_steer(
        self,
        *,
        thread_id: str,
        expected_turn_id: str,
        text: str,
        client_user_message_id: str | None = None,
    ) -> dict[str, Any]:
        """Send a fenced `turn/steer` pinned strictly to `expectedTurnId`."""
        if not (thread_id or "").strip():
            raise TurnSteerRejectedError("thread_id is required for turn/steer.", code="missing_thread_id")
        if not (expected_turn_id or "").strip():
            raise TurnSteerRejectedError("expectedTurnId is required for turn/steer.", code="missing_expected_turn_id")
        approvals = self.pending_approvals(thread_id)
        if approvals:
            raise TurnSteerRejectedError(
                f"Blocked turn/steer: {len(approvals)} approval prompt(s) pending on thread {thread_id}.",
                code="pending_approval_prompt",
            )
        known_turn = self.active_turn_id(thread_id)
        if known_turn and known_turn != expected_turn_id:
            raise TurnSteerRejectedError(
                f"Stale expectedTurnId: requested {expected_turn_id}, active turn is {known_turn}.",
                code="stale_expected_turn_id",
            )
        params: dict[str, Any] = {
            "threadId": thread_id,
            "expectedTurnId": expected_turn_id,
            "input": [{"type": "text", "text": text}],
        }
        if client_user_message_id:
            params["clientUserMessageId"] = client_user_message_id
        return self.request("turn/steer", params, unknown_on_disconnect=True)

    def turn_interrupt(self, *, thread_id: str, turn_id: str) -> dict[str, Any]:
        return self.request("turn/interrupt", {"threadId": thread_id, "turnId": turn_id})


def _backup_board_ro(board_path: Path) -> sqlite3.Connection | None:
    if not board_path.is_file():
        return None
    try:
        src = sqlite3.connect(f"file:{board_path}?mode=ro", uri=True, timeout=5.0)
    except sqlite3.OperationalError:
        try:
            src = sqlite3.connect(f"file:{board_path}?mode=ro&immutable=1", uri=True, timeout=5.0)
        except sqlite3.OperationalError:
            return None
    mem = sqlite3.connect(":memory:")
    try:
        src.backup(mem)
    finally:
        src.close()
    mem.row_factory = sqlite3.Row
    return mem


class InterveneController:
    """Truthful fenced outbox for steering live agents, pinning anchors, and computing catch-up briefs."""

    def __init__(
        self,
        *,
        board_loader: Callable[[], Any],
        codex_client_resolver: Callable[[str], CodexAppServerClient | None] | None = None,
        terminal_frame_checker: Callable[[str, str, str | None], dict[str, Any]] | None = None,
    ) -> None:
        self._board_loader = board_loader
        self._codex_client_resolver = codex_client_resolver
        self._terminal_frame_checker = terminal_frame_checker
        self._lock = threading.RLock()

    def _ensure_agent_exists(self, board_mod: Any, conn: sqlite3.Connection, name: str, provider: str = "human") -> None:
        if board_mod.get_agent(conn, name) is not None:
            return
        prov = provider if provider in board_mod.PROVIDERS else "human"
        stamp = board_mod.now_iso()
        with board_mod.write_tx(conn):
            conn.execute(
                "INSERT OR IGNORE INTO agents (name, provider, parent, registered_ts, last_seen_ts, meta) "
                "VALUES (?, ?, NULL, ?, ?, '{}')",
                (name, prov, stamp, stamp),
            )

    def _check_pane_and_approval_safety(
        self,
        *,
        adapter: str | None,
        pane_id: str | None,
        expected_pane_generation: str | None,
    ) -> tuple[bool, str | None, str | None]:
        """Verify pane identity/generation and detect pending approval prompts in live terminal frames."""
        if not pane_id or self._terminal_frame_checker is None:
            return True, None, None
        frame = self._terminal_frame_checker(adapter or "wezterm", pane_id, expected_pane_generation)
        if not isinstance(frame, dict):
            return True, None, None
        if frame.get("stale") or frame.get("ok") is False:
            actual_gen = str(frame.get("paneGeneration") or frame.get("generation") or "")
            if expected_pane_generation and actual_gen and actual_gen != expected_pane_generation:
                return (
                    False,
                    "pane_generation_mismatch",
                    f"Pane {pane_id} generation changed ({expected_pane_generation} -> {actual_gen}); refusing steer into reused pane.",
                )
            return (
                False,
                "pane_stale_or_missing",
                str(frame.get("error") or f"Pane {pane_id} is stale or unavailable."),
            )
        actual_gen = str(frame.get("paneGeneration") or frame.get("generation") or "")
        if expected_pane_generation and actual_gen and actual_gen != expected_pane_generation:
            return (
                False,
                "pane_generation_mismatch",
                f"Pane {pane_id} generation changed ({expected_pane_generation} -> {actual_gen}); refusing steer into reused pane.",
            )
        screen_text = str(frame.get("plainText") or frame.get("text") or frame.get("visibleText") or "")
        for rx in APPROVAL_TEXT_PATTERNS:
            if rx.search(screen_text):
                return (
                    False,
                    "pending_approval_prompt",
                    f"Pane {pane_id} is currently waiting on an approval prompt; resolve approval before steering.",
                )
        return True, None, None

    def retry_intervention(self, board_path: Path, intervention_id: str) -> dict[str, Any]:
        """Guard explicitly against auto-retrying an `outcome_unknown` intervention."""
        board_mod = self._board_loader()
        conn = board_mod.connect(board_path)
        try:
            existing = board_mod.get_intervention(conn, intervention_id)
            if existing is None:
                raise InterventionError(f"Intervention not found: {intervention_id}", code="not_found", status=404)
            if existing["state"] == "outcome_unknown":
                raise InterventionError(
                    "Refusing automatic re-dispatch on outcome_unknown intervention; inspect remote turn state and issue a new explicit correction if needed.",
                    code="outcome_unknown_no_auto_retry",
                    status=409,
                )
            if existing["state"] in (
                "accepted_by_turn",
                "recorded_in_transcript",
                "handled",
                "queued_for_next_turn",
                "observed",
            ):
                return {"ok": True, "alreadySettled": True, "intervention": existing}
            raise InterventionError(
                f"Intervention {intervention_id} is in terminal state '{existing['state']}'; create a fresh intervention instead.",
                code="intervention_not_retryable",
                status=409,
            )
        finally:
            conn.close()

    def execute_steer(
        self,
        *,
        board_path: Path,
        teamup_dir: Path,
        root_id: str,
        run_id: str,
        correction_text: str,
        target_mode: str = "turn_steer",
        provider: str = "codex",
        participant_id: str | None = None,
        launch_id: str | None = None,
        provider_session_id: str | None = None,
        expected_turn_id: str | None = None,
        pane_id: str | None = None,
        pane_generation: str | None = None,
        terminal_adapter: str | None = None,
        raw_locator: str | None = None,
        quoted_excerpt: str | None = None,
        event_seq: int | None = None,
        byte_offset: int | None = None,
        event_unbound: bool = False,
        orchestrator: str = "claude",
        sender: str = "darrell",
        thread: str = "interventions",
    ) -> dict[str, Any]:
        """Run the full fenced outbox lifecycle for one operator steer / correction."""
        clean_text = (correction_text or "").strip()
        if not clean_text:
            raise InterventionError("correctionText is required.", code="missing_correction", status=400)
        mode = (target_mode or "turn_steer").strip().lower()
        if mode not in ("turn_steer", "next_turn_queue", "board_correction_only"):
            raise InterventionError(f"Unsupported targetMode: {mode}", code="invalid_target_mode", status=400)

        # Guard 1: NEVER steer an unbound event!
        if event_unbound or (launch_id or "").strip().lower() == "unbound":
            raise InterventionError(
                "Cannot steer an unbound event; wait for launch attribution or select a bound trace step.",
                code="unbound_event_blocked",
                status=409,
            )

        board_mod = self._board_loader()
        conn = board_mod.connect(board_path)
        try:
            self._ensure_agent_exists(board_mod, conn, sender, "human")
            orch_name = (orchestrator or "all").strip() or "all"
            if orch_name != "all":
                orch_prov = "claude" if "claude" in orch_name else ("openai" if "codex" in orch_name else "human")
                self._ensure_agent_exists(board_mod, conn, orch_name, orch_prov)
            target_recipient = participant_id or provider or "all"
            if target_recipient != "all":
                tprov = "claude" if "claude" in target_recipient else ("openai" if "codex" in target_recipient else ("google" if "agy" in target_recipient else "human"))
                self._ensure_agent_exists(board_mod, conn, target_recipient, tprov)

            # Step 1: Persist `saved` row in board.sqlite (claim_generation = 1)
            rec = board_mod.create_intervention(
                conn,
                run_id=run_id or root_id,
                participant_id=participant_id,
                launch_id=launch_id,
                provider=provider,
                provider_session_id=provider_session_id,
                expected_turn_id=expected_turn_id,
                pane_id=pane_id,
                pane_generation=pane_generation,
                target_mode=mode,
                correction_text=clean_text,
                quoted_excerpt=quoted_excerpt,
                state="saved",
                claim_generation=1,
            )
            iid = rec["intervention_id"]

            # Guard 2: Pane generation & live approval prompt check BEFORE dispatch
            pane_ok, pane_code, pane_err = self._check_pane_and_approval_safety(
                adapter=terminal_adapter,
                pane_id=pane_id,
                expected_pane_generation=pane_generation,
            )
            if not pane_ok:
                rejected = board_mod.update_intervention_state(
                    conn,
                    iid,
                    state="rejected",
                    expected_claim_generation=1,
                    bump_claim_generation=True,
                    receipt={"rejectedReason": pane_code, "error": pane_err},
                    steered=False,
                )
                return {
                    "ok": False,
                    "status": 409,
                    "code": pane_code,
                    "error": pane_err,
                    "intervention": rejected,
                    "boardMessage": None,
                    "orchestratorNotice": None,
                    "anchor": None,
                }

            # Guard 3: Transition atomically saved -> dispatched (fenced claim_generation 1 -> 2)
            dispatched = board_mod.update_intervention_state(
                conn,
                iid,
                state="dispatched",
                expected_claim_generation=1,
                bump_claim_generation=True,
                receipt={"dispatchedAtUtc": _utc_now_iso(), "targetMode": mode},
            )
            gen_after_dispatch = int(dispatched["claim_generation"])

            # Step 2: Deliver according to mode (outside any DB lock!)
            final_state = "observed"
            steered_flag = False
            delivery_receipt: dict[str, Any] = {"deliveryMode": mode}

            if mode == "turn_steer":
                client = (
                    self._codex_client_resolver(provider_session_id or run_id)
                    if self._codex_client_resolver is not None
                    else None
                )
                if client is None:
                    rejected = board_mod.update_intervention_state(
                        conn,
                        iid,
                        state="rejected",
                        expected_claim_generation=gen_after_dispatch,
                        bump_claim_generation=True,
                        receipt={
                            "rejectedReason": "no_active_app_server_session",
                            "error": "No active Codex app-server turn is attached; use next_turn_queue or board_correction_only.",
                        },
                        steered=False,
                    )
                    return {
                        "ok": False,
                        "status": 409,
                        "code": "no_active_app_server_session",
                        "error": rejected["receipt"]["error"],
                        "intervention": rejected,
                        "boardMessage": None,
                        "orchestratorNotice": None,
                        "anchor": None,
                    }
                try:
                    rpc_receipt = client.turn_steer(
                        thread_id=str(provider_session_id or ""),
                        expected_turn_id=str(expected_turn_id or ""),
                        text=clean_text,
                        client_user_message_id=iid,
                    )
                    final_state = "accepted_by_turn"
                    steered_flag = True
                    delivery_receipt.update(
                        {
                            "method": "turn/steer",
                            "turnId": rpc_receipt.get("turnId") or expected_turn_id,
                            "threadId": provider_session_id,
                            "acceptedAtUtc": _utc_now_iso(),
                            "deliveryStage": "accepted",
                            "deliveryVerified": True,
                        }
                    )
                except TurnSteerRejectedError as exc:
                    rejected = board_mod.update_intervention_state(
                        conn,
                        iid,
                        state="rejected",
                        expected_claim_generation=gen_after_dispatch,
                        bump_claim_generation=True,
                        receipt={
                            "rejectedReason": exc.code,
                            "rpcCode": exc.rpc_code,
                            "error": str(exc),
                        },
                        steered=False,
                    )
                    return {
                        "ok": False,
                        "status": 409,
                        "code": exc.code,
                        "error": str(exc),
                        "intervention": rejected,
                        "boardMessage": None,
                        "orchestratorNotice": None,
                        "anchor": None,
                    }
                except TurnSteerOutcomeUnknownError as exc:
                    unknown_row = board_mod.update_intervention_state(
                        conn,
                        iid,
                        state="outcome_unknown",
                        expected_claim_generation=gen_after_dispatch,
                        bump_claim_generation=True,
                        receipt={
                            "unknownReason": exc.code,
                            "error": str(exc),
                            "autoRetryForbidden": True,
                        },
                        steered=False,
                    )
                    return {
                        "ok": False,
                        "status": 504,
                        "code": "outcome_unknown",
                        "error": str(exc),
                        "intervention": unknown_row,
                        "boardMessage": None,
                        "orchestratorNotice": None,
                        "anchor": None,
                    }

            elif mode == "next_turn_queue":
                inbox_path = board_mod.inbox_file(teamup_dir, target_recipient)
                inbox_path.parent.mkdir(parents=True, exist_ok=True)
                queued_line = (
                    f"[{_utc_now_iso()}] [INTERVENTION {iid}] "
                    f"(from={sender} launch={launch_id or 'none'} locator={raw_locator or 'none'}) "
                    f"{clean_text}"
                )
                with inbox_path.open("a", encoding="utf-8") as fh:
                    fh.write(queued_line + "\n")
                final_state = "queued_for_next_turn"
                # Honest 5-stage delivery: queueing is Stage 2 (queued), never Stage 3+ (accepted/steered).
                steered_flag = False
                delivery_receipt.update(
                    {
                        "method": "next_turn_queue",
                        "inboxPath": str(inbox_path),
                        "queuedAtUtc": _utc_now_iso(),
                        "deliveryStage": "queued",
                        "deliveryVerified": False,
                        "correctionSha256": hashlib.sha256(clean_text.encode("utf-8")).hexdigest(),
                    }
                )
            else:
                final_state = "observed"
                steered_flag = False
                delivery_receipt.update(
                    {
                        "method": "board_correction_only",
                        "observedAtUtc": _utc_now_iso(),
                        "deliveryStage": "observed",
                        "deliveryVerified": False,
                    }
                )

            # Step 3: Atomically commit board correction + trace anchor, PLUS orchestrator notice!
            if steered_flag:
                status_tag = "[STEERED]"
            elif final_state == "queued_for_next_turn":
                status_tag = "[QUEUED]"
            else:
                status_tag = "[OBSERVED]"
            lead_body = f"{status_tag} ({final_state}) {clean_text}"
            if len(lead_body) > board_mod.BODY_MAX:
                lead_body = lead_body[: board_mod.BODY_MAX - 3].rstrip() + "..."

            anchor_specs = []
            if any(x for x in (raw_locator, launch_id, provider_session_id, quoted_excerpt)):
                anchor_specs.append(
                    {
                        "launch_id": launch_id or None,
                        "provider": provider or None,
                        "provider_session_id": provider_session_id or None,
                        "event_seq": event_seq,
                        "byte_offset": byte_offset,
                        "raw_locator": raw_locator or None,
                        "quoted_excerpt": quoted_excerpt or None,
                    }
                )

            msg_row, _, pinned_anchors = board_mod.post_message_with_anchors(
                conn,
                sender=sender,
                recipient=target_recipient,
                thread=thread,
                kind="note",
                body=lead_body,
                anchor_specs=anchor_specs,
            )
            anchor_row = pinned_anchors[0] if pinned_anchors else None
            anchor_id = anchor_row["anchor_id"] if anchor_row else None

            receipt_turn = delivery_receipt.get("turnId") or expected_turn_id or "none"
            notice_body = (
                f"{status_tag} Operator steered {target_recipient} "
                f"(state={final_state}, turn={receipt_turn}, anchor={anchor_id or 'none'}): "
                f"{clean_text}"
            )
            if len(notice_body) > board_mod.BODY_MAX:
                notice_body = notice_body[: board_mod.BODY_MAX - 3].rstrip() + "..."
            notice_row, _ = board_mod.insert_message(
                conn,
                sender,
                orch_name,
                thread,
                "note",
                notice_body,
                [],
                int(msg_row["id"]),
            )

            settled = board_mod.update_intervention_state(
                conn,
                iid,
                state=final_state,
                expected_claim_generation=gen_after_dispatch,
                bump_claim_generation=True,
                receipt=delivery_receipt,
                steered=steered_flag,
                board_message_id=int(msg_row["id"]),
                orchestrator_notice_msg_id=int(notice_row["id"]),
                anchor_id=anchor_id,
            )

            return {
                "ok": True,
                "status": 200,
                "intervention": settled,
                "boardMessage": board_mod.row_dict(msg_row),
                "orchestratorNotice": board_mod.row_dict(notice_row),
                "anchor": anchor_row,
            }
        finally:
            conn.close()

    def reconcile_intervention_transcript(
        self,
        *,
        board_path: Path,
        intervention_id: str,
        transcript_path: str | Path,
        expected_uuid: str | None = None,
        launch_id: str | None = None,
        reply_text: str | None = None,
    ) -> dict[str, Any]:
        """Verify an intervention in a native transcript and advance to recorded_in_transcript or handled."""
        board_mod = self._board_loader()
        conn = board_mod.connect(board_path)
        try:
            existing = board_mod.get_intervention(conn, intervention_id)
            if existing is None:
                raise InterventionError(f"Intervention not found: {intervention_id}", code="not_found", status=404)
            loc = board_mod.locate_intervention_in_transcript(
                transcript_path,
                intervention_id=existing["intervention_id"],
                correction_text=str(existing.get("correction_text") or ""),
                expected_uuid=expected_uuid,
            )
            if not loc["found"]:
                return {"ok": True, "verified": False, "intervention": existing, "location": loc}

            cur_gen = int(existing["claim_generation"])
            recorded = board_mod.update_intervention_state(
                conn,
                intervention_id,
                state="recorded_in_transcript",
                expected_claim_generation=cur_gen,
                bump_claim_generation=True,
                steered=True,
                transcript_entry_id=loc["entry_id"],
                transcript_parent_id=loc["parent_id"],
                receipt={
                    "transcriptVerified": True,
                    "transcriptPath": loc["transcript_path"],
                    "matchBasis": loc["match_basis"],
                    "transcriptLineNo": loc["line_no"],
                    "recordedAtUtc": _utc_now_iso(),
                    "deliveryVerified": True,
                },
            )
            settled = recorded
            has_reply = bool(loc.get("has_subsequent_assistant_reply")) or bool((reply_text or "").strip())
            if has_reply:
                settled = board_mod.update_intervention_state(
                    conn,
                    intervention_id,
                    state="handled",
                    expected_claim_generation=int(recorded["claim_generation"]),
                    bump_claim_generation=True,
                    steered=True,
                    handled_launch_id=launch_id or existing.get("launch_id"),
                    handled_at=_utc_now_iso(),
                    receipt={
                        "replyEntryId": loc.get("reply_entry_id"),
                        "handledReplySha256": (
                            hashlib.sha256(reply_text.encode("utf-8")).hexdigest()
                            if (reply_text or "").strip()
                            else None
                        ),
                    },
                )
            return {"ok": True, "verified": True, "intervention": settled, "location": loc}
        finally:
            conn.close()

    def compute_since_last_visit(
        self,
        *,
        board_path: Path,
        root_id: str,
        viewer_key: str = "darrell",
        camera_safe: bool = False,
    ) -> dict[str, Any]:
        """Compute deterministic 5-question catch-up brief, repetition notices, and host-only Decision Cards."""
        full_viewer_key = f"{viewer_key}:{root_id}"
        mem = _backup_board_ro(board_path)
        if mem is None:
            empty_sort = reportSort.sort_board_report({})
            return {
                "ok": True,
                "rootId": root_id,
                "viewerKey": full_viewer_key,
                "hasUnseen": False,
                "cursor": {
                    "lastSeenTs": None,
                    "lastMessageId": 0,
                    "latestMessageId": 0,
                    "lastRevisionSeq": 0,
                    "latestRevisionSeq": 0,
                },
                "sortDecision": empty_sort,
                "blockingDecisions": [],
                "unresolvedDisagreements": [],
                "repetitions": [],
                "decisionCards": [],
                "recentCardObservations": [],
                "fiveQuestions": {
                    "lastDecision": None,
                    "whatChanged": {"total": 0, "messages": 0, "findings": 0, "interventions": 0},
                    "activeDisagreements": [],
                    "continuesAutonomously": [],
                    "needsHumanActionNow": [],
                },
                "changesSinceLastVisit": {"newMessagesCount": 0, "newFindingsCount": 0, "newInterventionsCount": 0, "items": []},
                "nextAction": "No board activity yet for this run.",
            }
        try:
            tables = {
                str(r[0])
                for r in mem.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
                ).fetchall()
            }
            last_msg_id = 0
            last_rev_seq = 0
            last_seen_ts: str | None = None
            if "since_last_visit_cursors" in tables:
                cur_row = mem.execute(
                    "SELECT * FROM since_last_visit_cursors WHERE viewer_key = ?", (full_viewer_key,)
                ).fetchone()
                if cur_row is not None:
                    last_msg_id = int(cur_row["last_message_id"] or 0)
                    last_seen_ts = cur_row["last_seen_ts"]
                    if "last_revision_seq" in cur_row.keys():
                        last_rev_seq = int(cur_row["last_revision_seq"] or 0)

            # Read monotonic board_revisions sequence map when available (eliminates timestamp races!)
            latest_rev_seq = 0
            entity_max_seq: dict[tuple[str, str], int] = {}
            has_revisions = False
            if "board_revisions" in tables:
                rev_rows = mem.execute(
                    "SELECT entity_type, entity_id, MAX(seq) AS max_seq FROM board_revisions GROUP BY entity_type, entity_id"
                ).fetchall()
                if rev_rows:
                    has_revisions = True
                    for rr in rev_rows:
                        mseq = int(rr["max_seq"] or 0)
                        entity_max_seq[(str(rr["entity_type"]), str(rr["entity_id"]))] = mseq
                        if mseq > latest_rev_seq:
                            latest_rev_seq = mseq
                mx_row = mem.execute("SELECT COALESCE(MAX(seq), 0) AS mx FROM board_revisions").fetchone()
                if mx_row:
                    latest_rev_seq = max(latest_rev_seq, int(mx_row["mx"] or 0))

            blocking: list[dict[str, Any]] = []
            disagreements: list[dict[str, Any]] = []
            recent_items: list[dict[str, Any]] = []
            continuing: list[dict[str, Any]] = []
            last_decision: dict[str, Any] | None = None
            new_msgs = 0
            new_findings = 0
            new_interventions = 0
            max_msg_id = last_msg_id
            outcome_unknown_count = 0
            queued_interventions_count = 0
            running_participants_count = 0

            if "messages" in tables:
                rows = mem.execute("SELECT * FROM messages ORDER BY id ASC").fetchall()
                for r in rows:
                    mid = int(r["id"])
                    if mid > max_msg_id:
                        max_msg_id = mid
                    kind = str(r["kind"] or "")
                    status = str(r["status"] or "")
                    sender = str(r["sender"] or "")
                    body_first = str(r["body"] or "").splitlines()[0][:180] if r["body"] else ""
                    if sender.lower() == "darrell" or kind == "close":
                        last_decision = {
                            "source": "board_message",
                            "id": mid,
                            "kind": kind,
                            "summary": body_first,
                            "tsUtc": r["ts"],
                        }
                    if status == "open" and kind in ("request", "question"):
                        blocking.append(
                            {
                                "type": "open_message",
                                "id": mid,
                                "sender": sender,
                                "recipient": r["recipient"],
                                "kind": kind,
                                "thread": r["thread"],
                                "summary": body_first,
                                "tsUtc": r["ts"],
                            }
                        )
                    if kind == "veto":
                        disagreements.append(
                            {
                                "type": "veto",
                                "id": mid,
                                "sender": sender,
                                "replyTo": r["reply_to"],
                                "thread": r["thread"],
                                "summary": body_first,
                                "tsUtc": r["ts"],
                            }
                        )
                    msg_seq = entity_max_seq.get(("message", str(mid)), 0)
                    is_new_msg = (msg_seq > last_rev_seq) if (has_revisions and msg_seq > 0) else (mid > last_msg_id)
                    if is_new_msg:
                        new_msgs += 1
                        recent_items.append(
                            {
                                "type": "message",
                                "id": mid,
                                "revisionSeq": msg_seq or None,
                                "title": f"{sender} -> {r['recipient']} [{kind}]",
                                "summary": body_first[:160],
                                "tsUtc": r["ts"],
                            }
                        )

            if "findings" in tables:
                rows = mem.execute("SELECT * FROM findings ORDER BY updated_ts DESC, id DESC").fetchall()
                for r in rows:
                    fid = int(r["id"])
                    state = str(r["state"] or "")
                    sev = str(r["severity"] or "")
                    updated = str(r["updated_ts"] or r["created_ts"] or "")
                    if state == "open" and sev in ("P0", "P1"):
                        blocking.append(
                            {
                                "type": "open_finding",
                                "id": fid,
                                "key": r["key"],
                                "severity": sev,
                                "location": r["location"],
                                "summary": str(r["body"] or "")[:180],
                                "tsUtc": updated,
                            }
                        )
                    if state == "rejected":
                        disagreements.append(
                            {
                                "type": "rejected_finding",
                                "id": fid,
                                "key": r["key"],
                                "severity": sev,
                                "summary": str(r["reason"] or r["body"] or "")[:180],
                                "tsUtc": updated,
                            }
                        )
                    f_seq = entity_max_seq.get(("finding", str(fid)), 0)
                    is_new_finding = (
                        (f_seq > last_rev_seq)
                        if (has_revisions and f_seq > 0)
                        else (not last_seen_ts or bool(updated and updated > last_seen_ts))
                    )
                    if is_new_finding:
                        new_findings += 1
                        recent_items.append(
                            {
                                "type": "finding",
                                "id": fid,
                                "revisionSeq": f_seq or None,
                                "title": f"{sev} {r['key']} ({state})",
                                "summary": str(r["body"] or "")[:160],
                                "tsUtc": updated,
                            }
                        )

            if "interventions" in tables:
                rows = mem.execute("SELECT * FROM interventions ORDER BY updated_at DESC").fetchall()
                for r in rows:
                    iid = str(r["intervention_id"])
                    st = str(r["state"] or "")
                    updated = str(r["updated_at"] or r["created_at"] or "")
                    if st == "outcome_unknown":
                        outcome_unknown_count += 1
                        blocking.append(
                            {
                                "type": "outcome_unknown_intervention",
                                "id": iid,
                                "launchId": r["launch_id"],
                                "summary": f"Verify whether turn received: {str(r['correction_text'] or '')[:140]}",
                                "tsUtc": updated,
                            }
                        )
                    elif st == "queued_for_next_turn":
                        queued_interventions_count += 1
                        continuing.append(
                            {
                                "type": "queued_intervention",
                                "id": iid,
                                "label": f"Queued correction for {r['participant_id'] or r['provider'] or 'agent'}",
                                "summary": str(r["correction_text"] or "")[:120],
                            }
                        )
                    if last_decision is None or str(updated) > str(last_decision.get("tsUtc") or ""):
                        last_decision = {
                            "source": "intervention",
                            "id": iid,
                            "kind": st,
                            "summary": str(r["correction_text"] or "")[:160],
                            "tsUtc": updated,
                        }
                    iv_seq = entity_max_seq.get(("intervention", iid), 0)
                    is_new_iv = (
                        (iv_seq > last_rev_seq)
                        if (has_revisions and iv_seq > 0)
                        else (not last_seen_ts or bool(updated and updated > last_seen_ts))
                    )
                    if is_new_iv:
                        new_interventions += 1
                        recent_items.append(
                            {
                                "type": "intervention",
                                "id": iid,
                                "revisionSeq": iv_seq or None,
                                "title": f"Steer ({st})",
                                "summary": str(r["correction_text"] or "")[:160],
                                "tsUtc": updated,
                            }
                        )

            if "team_participants" in tables:
                p_rows = mem.execute("SELECT * FROM team_participants ORDER BY rowid ASC").fetchall()
                for pr in p_rows:
                    if str(pr["status"] or "").lower() == "running":
                        running_participants_count += 1
                        continuing.append(
                            {
                                "type": "running_participant",
                                "id": pr["participant_id"],
                                "label": f"{pr['provider']} ({pr['role'] or 'participant'})",
                                "summary": f"Model {pr['observed_model'] or pr['requested_model'] or 'default'} running",
                            }
                        )

            recent_card_obs: list[dict[str, Any]] = []
            if "card_observations" in tables:
                c_rows = mem.execute(
                    "SELECT * FROM card_observations WHERE root_id = ? ORDER BY created_at DESC, rowid DESC LIMIT 10",
                    (root_id,),
                ).fetchall()
                for cr in c_rows:
                    item = {k: cr[k] for k in cr.keys()}
                    item["has_effect"] = bool(item.get("has_effect"))
                    try:
                        item["detail"] = json.loads(item.get("detail_json") or "{}")
                    except json.JSONDecodeError:
                        item["detail"] = {}
                    recent_card_obs.append(item)
                    if item["outcome"] == "accepted" and (
                        last_decision is None or str(item["created_at"]) > str(last_decision.get("tsUtc") or "")
                    ):
                        last_decision = {
                            "source": "decision_card",
                            "id": item["obs_id"],
                            "kind": item["action_id"],
                            "summary": f"{item['action_id']} on {item['card_id']}",
                            "tsUtc": item["created_at"],
                        }

            # Scan captured run traces for repeated failing/working tool streaks (never auto-kills!)
            repetitions = reportSort.scan_teamup_run_repetitions(board_path.parent, camera_safe=camera_safe)

            unseen_total = new_msgs + new_findings + new_interventions
            sort_decision = reportSort.sort_board_report(
                {
                    "outcomeUnknownCount": outcome_unknown_count,
                    "blockingCount": len(blocking),
                    "disagreementCount": len(disagreements),
                    "repetitionCount": len(repetitions),
                    "runningParticipantsCount": running_participants_count,
                    "queuedInterventionsCount": queued_interventions_count,
                    "unseenChangesCount": unseen_total,
                }
            )
            decision_cards = reportSort.build_decision_cards(
                root_id=root_id,
                blocking_decisions=blocking,
                disagreements=disagreements,
                repetitions=repetitions,
                revision_seq=latest_rev_seq,
            )

            recent_items.sort(
                key=lambda x: (int(x.get("revisionSeq") or 0), str(x.get("tsUtc") or "")),
                reverse=True,
            )
            if blocking:
                first = blocking[0]
                next_action = f"Resolve {first['type'].replace('_', ' ')}: {first['summary']}"
            elif repetitions:
                rep0 = repetitions[0]
                next_action = f"Inspect {rep0['count']}x {rep0['outcome']} {rep0['toolName']} streak ({rep0['operationPreview'][:100]})."
            elif disagreements:
                first = disagreements[0]
                next_action = f"Review disagreement ({first['type']}): {first['summary']}"
            elif continuing:
                next_action = sort_decision["reason"]
            elif recent_items:
                next_action = f"Review {unseen_total} revision(s) and mark caught up."
            else:
                next_action = "All caught up. No blocking decisions."

            needs_now: list[dict[str, Any]] = list(blocking[:5])
            for rep in repetitions[:3]:
                needs_now.append(
                    {
                        "type": "repeated_tool",
                        "id": rep["identity"],
                        "severity": "P1" if rep["outcome"] == "failed" else "warn",
                        "summary": f"{rep['count']}x {rep['outcome']} {rep['toolName']}: {rep['operationPreview']}",
                        "first": rep["first"],
                        "latest": rep["latest"],
                    }
                )

            return {
                "ok": True,
                "rootId": root_id,
                "viewerKey": full_viewer_key,
                "hasUnseen": bool(blocking or repetitions or unseen_total > 0),
                "cursor": {
                    "lastSeenTs": last_seen_ts,
                    "lastMessageId": last_msg_id,
                    "latestMessageId": max_msg_id,
                    "lastRevisionSeq": last_rev_seq,
                    "latestRevisionSeq": latest_rev_seq,
                },
                "sortDecision": sort_decision,
                "blockingDecisions": blocking[:5],
                "unresolvedDisagreements": disagreements[:5],
                "repetitions": repetitions[:5],
                "decisionCards": decision_cards[:6],
                "recentCardObservations": recent_card_obs[:10],
                "fiveQuestions": {
                    "lastDecision": last_decision,
                    "whatChanged": {
                        "total": unseen_total,
                        "messages": new_msgs,
                        "findings": new_findings,
                        "interventions": new_interventions,
                        "fromSeq": last_rev_seq,
                        "toSeq": latest_rev_seq,
                    },
                    "activeDisagreements": disagreements[:5],
                    "continuesAutonomously": continuing[:5],
                    "needsHumanActionNow": needs_now[:5],
                },
                "changesSinceLastVisit": {
                    "newMessagesCount": new_msgs,
                    "newFindingsCount": new_findings,
                    "newInterventionsCount": new_interventions,
                    "items": recent_items[:5],
                },
                "nextAction": next_action,
            }
        finally:
            mem.close()

    def ack_since_last_visit(
        self,
        *,
        board_path: Path,
        root_id: str,
        viewer_key: str = "darrell",
        last_message_id: int | None = None,
        last_revision_seq: int | None = None,
    ) -> dict[str, Any]:
        board_mod = self._board_loader()
        conn = board_mod.connect(board_path)
        try:
            if last_message_id is None:
                row = conn.execute("SELECT COALESCE(MAX(id), 0) AS mx FROM messages").fetchone()
                last_message_id = int(row["mx"]) if row else 0
            if last_revision_seq is None:
                last_revision_seq = board_mod.latest_revision_seq(conn)
            cur = board_mod.upsert_visit_cursor(
                conn,
                viewer_key=f"{viewer_key}:{root_id}",
                root_id=root_id,
                last_seen_ts=_utc_now_iso(),
                last_message_id=int(last_message_id),
                last_revision_seq=int(last_revision_seq),
            )
            return {"ok": True, "rootId": root_id, "cursor": cur}
        finally:
            conn.close()

    def execute_decision_card_action(
        self,
        *,
        board_path: Path,
        root_id: str,
        card_id: str,
        lifecycle_id: str,
        offer_id: str,
        action_id: str,
        action_origin: str = "host_chrome",
        actor: str = "darrell",
        note: str = "",
    ) -> dict[str, Any]:
        """Execute a host-only Decision Card action with consent separation and (lifecycleId, offerId) checks."""
        clean_origin = (action_origin or "host_chrome").strip().lower()
        if clean_origin not in ("host_chrome", "agent_bridge"):
            raise InterventionError("actionOrigin must be 'host_chrome' or 'agent_bridge'.", code="invalid_origin", status=400)
        clean_action = (action_id or "").strip()
        if not clean_action:
            raise InterventionError("actionId is required.", code="missing_action", status=400)

        current_slv = self.compute_since_last_visit(board_path=board_path, root_id=root_id, viewer_key=actor)
        cards = current_slv.get("decisionCards") or []
        matched_card = next((c for c in cards if c.get("cardId") == card_id), None)

        board_mod = self._board_loader()
        conn = board_mod.connect(board_path)
        try:
            # 1. Determine whether action carries a host effect (or defer/critique)
            action_spec = None
            if matched_card:
                action_spec = next((a for a in (matched_card.get("actions") or []) if a.get("id") == clean_action), None)
            has_effect = bool(
                (action_spec and (action_spec.get("effect") or action_spec.get("until") or action_spec.get("critique")))
                or clean_action in ("resolve_decision", "defer_card", "close_question", "ack_repetition")
            )

            # Consent separation gate (`bridgeActions.ts`): agent bridge can NEVER trigger host-effect actions!
            if has_effect and clean_origin != "host_chrome":
                obs = board_mod.record_card_observation(
                    conn,
                    card_id=card_id,
                    root_id=root_id,
                    lifecycle_id=lifecycle_id,
                    offer_id=offer_id,
                    action_id=clean_action,
                    action_origin=clean_origin,
                    has_effect=True,
                    outcome="consent_rejected",
                    actor=actor,
                    detail={"reason": "effect_action_requires_host_chrome"},
                )
                return {
                    "ok": False,
                    "status": 403,
                    "code": "consent_rejected",
                    "error": f"Action '{clean_action}' has a host effect and can only be triggered from host chrome.",
                    "observation": obs,
                }

            # 2. Stale-click check on (lifecycleId, offerId)
            if (
                matched_card is None
                or matched_card.get("lifecycleId") != lifecycle_id
                or matched_card.get("offerId") != offer_id
            ):
                obs = board_mod.record_card_observation(
                    conn,
                    card_id=card_id,
                    root_id=root_id,
                    lifecycle_id=lifecycle_id,
                    offer_id=offer_id,
                    action_id=clean_action,
                    action_origin=clean_origin,
                    has_effect=has_effect,
                    outcome="stale_rejected",
                    actor=actor,
                    detail={
                        "reason": "card_offer_stale_or_missing",
                        "currentOfferId": matched_card.get("offerId") if matched_card else None,
                    },
                )
                return {
                    "ok": False,
                    "status": 409,
                    "code": "stale_card_offer",
                    "error": "This Decision Card changed since it was rendered. Review the refreshed state before acting.",
                    "observation": obs,
                    "currentCard": matched_card,
                }

            # 3. Execute verified action
            if clean_action == "open_trace":
                obs = board_mod.record_card_observation(
                    conn,
                    card_id=card_id,
                    root_id=root_id,
                    lifecycle_id=lifecycle_id,
                    offer_id=offer_id,
                    action_id=clean_action,
                    action_origin=clean_origin,
                    has_effect=False,
                    outcome="opened_trace",
                    actor=actor,
                    detail={"traceTarget": matched_card.get("traceTarget") or {}},
                )
                return {
                    "ok": True,
                    "status": 200,
                    "observation": obs,
                    "traceTarget": matched_card.get("traceTarget") or {},
                }

            if clean_action == "resolve_decision" and matched_card.get("kind") == "open_message":
                msg_id = int(matched_card["targetId"])
                self._ensure_agent_exists(board_mod, conn, actor, "human")
                target_msg = board_mod.get_message(conn, msg_id)
                close_body = note.strip() or f"Resolved open {target_msg['kind']} #{msg_id} from Decision Card header."
                reply_row, _ = board_mod.insert_message(
                    conn,
                    actor,
                    target_msg["sender"],
                    target_msg["thread"],
                    "close",
                    close_body,
                    [],
                    msg_id,
                )
                with board_mod.write_tx(conn):
                    conn.execute("UPDATE messages SET status = 'closed' WHERE id = ?", (msg_id,))
                    board_mod._bump_revision(conn, "message", str(msg_id), "close:decision_card")
                obs = board_mod.record_card_observation(
                    conn,
                    card_id=card_id,
                    root_id=root_id,
                    lifecycle_id=lifecycle_id,
                    offer_id=offer_id,
                    action_id=clean_action,
                    action_origin=clean_origin,
                    has_effect=True,
                    outcome="accepted",
                    actor=actor,
                    detail={"closedMessageId": msg_id, "closeReplyId": int(reply_row["id"])},
                )
            else:
                obs = board_mod.record_card_observation(
                    conn,
                    card_id=card_id,
                    root_id=root_id,
                    lifecycle_id=lifecycle_id,
                    offer_id=offer_id,
                    action_id=clean_action,
                    action_origin=clean_origin,
                    has_effect=has_effect,
                    outcome="accepted",
                    actor=actor,
                    detail={"note": note.strip()[:240]} if note.strip() else {},
                )
        finally:
            conn.close()

        refreshed = self.compute_since_last_visit(board_path=board_path, root_id=root_id, viewer_key=actor)
        return {
            "ok": True,
            "status": 200,
            "observation": obs,
            "sinceLastVisit": refreshed,
        }
