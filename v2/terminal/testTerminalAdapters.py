"""Unit and read-only live discovery tests for v2/terminal modular adapters."""

from __future__ import annotations

import json
import threading
import unittest
from typing import Any

from terminal.adapters import sanitize_terminal_frame
from terminal.herdrAdapter import HerdrAdapter, resolve_herdr_binary
from terminal.muxDiscovery import MuxDiscoveryRegistry
from terminal.terminalApi import (
    handle_get_adapters,
    handle_get_frame,
    handle_post_popout,
    iter_frame_sse,
)
from terminal.weztermAdapter import TmuxAdapter, WezTermAdapter, ZellijAdapter


def _parse_sse_chunk(chunk: str) -> tuple[str, dict[str, Any]]:
    event_name = ""
    data_lines: list[str] = []
    for line in chunk.strip().splitlines():
        if line.startswith("event:"):
            event_name = line.split(":", 1)[1].strip()
        elif line.startswith("data:"):
            data_lines.append(line.split(":", 1)[1].strip())
    return event_name, json.loads("\n".join(data_lines))


class TestAnsiSanitizer(unittest.TestCase):
    def test_strips_osc52_osc8_titles_dcs_apc_and_preserves_sgr_colors(self) -> None:
        raw = (
            "\x1b]52;c;c2VjcmV0LWNsaXBib2FyZA==\x07"
            "\x1b]0;Malicious Window Title\x07"
            "\x1b]2;Tab Hijack\x1b\\"
            "\x1bP+q544e\x1b\\"
            "\x1b_Gi=1,a=T;AAAA\x1b\\"
            "\x1b[2J\x1b[8;50;120t"
            "\x1b(B"
            "\x1b[1;38;2;224;175;104mHERDR\x1b[0m "
            "\x1b]8;;https://evil.example/phish\x1b\\ClickLabel\x1b]8;;\x1b\\ "
            "\x1b[38:2::152:147:165m\x1b[48:2::242:233:225mWEZ\x1b[0m "
            "\x1b[38;5;220m256C\x1b[0m\r\n"
            "\x1b[32mPASS\x1b[0m"
        )
        res = sanitize_terminal_frame(raw, camera_safe=False)

        # Untrusted payloads must be completely removed from both ANSI and plain text
        for forbidden in (
            "c2VjcmV0LWNsaXBib2FyZA==",
            "Malicious Window Title",
            "Tab Hijack",
            "https://evil.example/phish",
            "\x1b]52",
            "\x1b]8;",
            "\x1b]0;",
            "\x1b]2;",
            "\x1bP",
            "\x1b_",
            "\x1b[2J",
            "\x1b(B",
        ):
            self.assertNotIn(forbidden, res["ansiText"])
            self.assertNotIn(forbidden, res["plainText"])

        # Visible text and hyperlink anchor text remain intact
        self.assertEqual(res["plainText"], "HERDR ClickLabel WEZ 256C\nPASS")
        self.assertEqual(res["lineCount"], 2)

        # Stripped counters record every untrusted control class
        stripped = res["strippedControls"]
        self.assertEqual(stripped.get("osc52_clipboard"), 1)
        self.assertEqual(stripped.get("osc8_hyperlink"), 2)
        self.assertEqual(stripped.get("osc_title"), 2)
        self.assertEqual(stripped.get("dcs_payload"), 1)
        self.assertEqual(stripped.get("apc_payload"), 1)
        self.assertEqual(stripped.get("csi_non_sgr"), 2)
        self.assertEqual(stripped.get("charset_escape"), 1)

        # Structured lines preserve exact truecolor (semicolon & colon), 256-color, and 16-color SGR
        line1_segs = res["lines"][0]["segments"]
        herdr_seg = next(s for s in line1_segs if s["text"] == "HERDR")
        self.assertEqual(herdr_seg["fg"], "#e0af68")
        self.assertTrue(herdr_seg.get("bold"))

        wez_seg = next(s for s in line1_segs if s["text"] == "WEZ")
        self.assertEqual(wez_seg["fg"], "#9893a5")
        self.assertEqual(wez_seg["bg"], "#f2e9e1")

        c256_seg = next(s for s in line1_segs if s["text"] == "256C")
        self.assertEqual(c256_seg["fg"], "#ffd700")

        line2_segs = res["lines"][1]["segments"]
        self.assertEqual(line2_segs[0]["text"], "PASS")
        self.assertEqual(line2_segs[0]["fg"], "#7ec699")

    def test_camera_safe_masks_paths_ips_tokens_without_mutating_source(self) -> None:
        source = (
            "\x1b[34m/Users/alice/projects/secretRepo\x1b[0m "
            "host=100.64.22.99 email=alice@example.com "
            "Authorization: Bearer tok_supersecret12345678 sk-proj-abcdef1234567890"
        )
        original_copy = str(source)
        res = sanitize_terminal_frame(source, camera_safe=True)
        self.assertEqual(source, original_copy)

        for secret in (
            "/Users/alice",
            "100.64.22.99",
            "alice@example.com",
            "tok_supersecret12345678",
            "sk-proj-abcdef1234567890",
        ):
            self.assertNotIn(secret, res["ansiText"])
            self.assertNotIn(secret, res["plainText"])
            self.assertNotIn(secret, json.dumps(res["lines"]))

        self.assertIn("/Users/[redacted]/projects/secretRepo", res["plainText"])
        self.assertIn("[tailnet-ip]", res["plainText"])
        self.assertIn("[redacted-email]", res["plainText"])
        self.assertIn("[redacted-token]", res["plainText"])


class TestModularAdaptersMocked(unittest.TestCase):
    def _make_herdr_snapshot(
        self,
        *,
        term_id: str = "term_aaa111",
        include_p1: bool = True,
    ) -> str:
        panes: list[dict[str, Any]] = []
        agents: list[dict[str, Any]] = []
        if include_p1:
            p1 = {
                "pane_id": "w18:p1V",
                "workspace_id": "w18",
                "tab_id": "w18:t8",
                "terminal_id": term_id,
                "revision": 2,
                "state_change_seq": 40,
                "agent": "claude",
                "agent_status": "working",
                "agent_session": {
                    "agent": "claude",
                    "kind": "id",
                    "source": "herdr:claude",
                    "value": "11111111-2222-3333-4444-555555555505",
                },
                "cwd": "/Users/alice/projects/app",
                "foreground_cwd": "/Users/alice/projects/app",
                "focused": True,
                "terminal_title": "✳ Build review",
                "terminal_title_stripped": "Build review",
                "scroll": {"viewport_rows": 32},
            }
            panes.append(p1)
            agents.append(p1)

        p2 = {
            "pane_id": "w18:pN",
            "workspace_id": "w18",
            "tab_id": "w18:t4",
            "terminal_id": "term_bbb222",
            "revision": 0,
            "state_change_seq": 12,
            "agent": "agy",
            "agent_status": "idle",
            "cwd": "/Users/alice/projects/app",
            "foreground_cwd": "/Users/alice/projects/app",
            "focused": False,
            "terminal_title_stripped": "Fuzzy title match only",
        }
        panes.append(p2)
        agents.append(p2)

        return json.dumps(
            {
                "id": "cli:api:snapshot",
                "result": {
                    "snapshot": {
                        "focused_pane_id": "w18:p1V" if include_p1 else "w18:pN",
                        "agents": agents,
                        "panes": panes,
                        "layouts": [
                            {
                                "panes": [
                                    {"pane_id": "w18:p1V", "rect": {"width": 120, "height": 34}},
                                    {"pane_id": "w18:pN", "rect": {"width": 120, "height": 28}},
                                ]
                            }
                        ],
                    }
                },
            }
        )

    def test_herdr_exact_vs_discovery_binding_and_stale_restart_detection(self) -> None:
        state = {"term_id": "term_aaa111", "include_p1": True, "frame": "\x1b[32mTurn 1 running\x1b[0m"}
        invocations: list[list[str]] = []

        def fake_runner(argv: list[str], _timeout: float) -> tuple[int, str, str]:
            invocations.append(argv)
            if argv[1:] == ["--version"]:
                return 0, "herdr 0.9.5\n", ""
            if argv[1:3] == ["api", "snapshot"]:
                return 0, self._make_herdr_snapshot(
                    term_id=state["term_id"], include_p1=state["include_p1"]
                ), ""
            if argv[1:3] == ["pane", "read"]:
                return 0, state["frame"], ""
            if argv[1:3] == ["agent", "focus"]:
                return 0, "", ""
            return 1, "", "unexpected command"

        herdr = HerdrAdapter(binary_override="/mock/herdr", cmd_runner=fake_runner)
        cap = herdr.probe_capabilities()
        self.assertTrue(cap.installed)
        self.assertEqual(cap.status, "ready")
        self.assertTrue(cap.can_observe_frame)
        self.assertFalse(cap.can_attach_interactive)

        panes = herdr.discover_panes()
        self.assertEqual(len(panes), 2)
        p1 = next(p for p in panes if p.pane_id == "w18:p1V")
        p2 = next(p for p in panes if p.pane_id == "w18:pN")

        # Strict session binding: explicit agent_session -> exact_session; title-only -> discovery_only
        self.assertEqual(p1.binding_confidence, "exact_session")
        self.assertEqual(p1.provider_session_id, "11111111-2222-3333-4444-555555555505")
        self.assertEqual(p1.pane_generation, "term_aaa111:r2")

        self.assertEqual(p2.binding_confidence, "discovery_only")
        self.assertIsNone(p2.provider_session_id)

        # Initial observation succeeds
        f1 = herdr.observe_frame("w18:p1V", camera_safe=True)
        self.assertTrue(f1.ok)
        self.assertFalse(f1.stale)
        self.assertEqual(f1.mode, "observe_only")
        self.assertEqual(f1.binding_confidence, "exact_session")
        self.assertIn("/Users/[redacted]", f1.cwd)

        # Pane silently restarts (same pane_id, new terminal_id) -> MUST report stale=True!
        state["term_id"] = "term_zzz999"
        f_restarted = herdr.observe_frame("w18:p1V")
        self.assertFalse(f_restarted.ok)
        self.assertTrue(f_restarted.stale)
        self.assertIn("restarted", f_restarted.error or "")

        # Explicit rebind with the new generation succeeds cleanly
        f_rebound = herdr.observe_frame("w18:p1V", expected_generation="term_zzz999:r2")
        self.assertTrue(f_rebound.ok)
        self.assertFalse(f_rebound.stale)

        # Pane disappears -> returns stale=True with clear error
        state["include_p1"] = False
        f_gone = herdr.observe_frame("w18:p1V")
        self.assertFalse(f_gone.ok)
        self.assertTrue(f_gone.stale)
        self.assertIn("no longer present", f_gone.error or "")

    def test_wezterm_tmux_zellij_capabilities_frames_and_popout(self) -> None:
        wez_calls: list[list[str]] = []

        def wez_runner(argv: list[str], _timeout: float) -> tuple[int, str, str]:
            wez_calls.append(argv)
            if argv[1:] == ["--version"]:
                return 0, "wezterm 20261121\n", ""
            if argv[1:] == ["cli", "list", "--format", "json"]:
                return 0, json.dumps(
                    [
                        {
                            "window_id": 0,
                            "tab_id": 1,
                            "pane_id": 7,
                            "workspace": "default",
                            "size": {"rows": 40, "cols": 120},
                            "title": "zsh",
                            "cwd": "file:///Users/alice/projects/repo/",
                            "is_active": True,
                            "tty_name": "/dev/ttys007",
                        }
                    ]
                ), ""
            if argv[1:3] == ["cli", "get-text"]:
                return 0, "\x1b[38:2::122:162:247mwez-output\x1b[0m\n", ""
            if argv[1:3] == ["cli", "activate-pane"]:
                return 0, "", ""
            return 1, "", "err"

        def tmux_runner(argv: list[str], _timeout: float) -> tuple[int, str, str]:
            if argv[1:] == ["-V"]:
                return 0, "tmux 3.8\n", ""
            if argv[1:3] == ["list-panes", "-a"]:
                if argv[-1] == "#{pane_id}":
                    return 0, "%4\n", ""
                return 0, "dev-team\t0\t%4\tclaude\t/Users/alice/repo\t1\t4201\t140\t44\n", ""
            if argv[1:3] == ["capture-pane", "-p"]:
                return 0, "\x1b[32mtmux line ok\x1b[0m\n", ""
            return 1, "", "err"

        def zellij_runner(argv: list[str], _timeout: float) -> tuple[int, str, str]:
            if argv[1:] == ["--version"]:
                return 0, "zellij 0.46.1\n", ""
            if argv[1:2] == ["list-sessions"]:
                return 0, "alpha-session [Created 2m ago]\nold-session [Created 1d ago] (EXITED - attach to resurrect)\n", ""
            return 1, "", "err"

        wez = WezTermAdapter(binary_override="/mock/wezterm", cmd_runner=wez_runner)
        tmux = TmuxAdapter(binary_override="/mock/tmux", cmd_runner=tmux_runner)
        zellij = ZellijAdapter(binary_override="/mock/zellij", cmd_runner=zellij_runner)
        reg = MuxDiscoveryRegistry([wez, tmux, zellij], cache_ttl_s=0.0)

        discovered = handle_get_adapters(registry=reg)
        self.assertTrue(discovered["ok"])
        self.assertEqual(discovered["preferredAdapter"], "wezterm")
        self.assertEqual(len(discovered["adapters"]), 3)
        self.assertEqual(len(discovered["panes"]), 4)  # 1 wez + 1 tmux + 2 zellij

        # WezTerm frame + validated integer popout
        wf = handle_get_frame("wezterm", "7", registry=reg)
        self.assertTrue(wf["ok"])
        self.assertEqual(wf["cwd"], "/Users/alice/projects/repo")
        self.assertEqual(wf["lines"][0]["segments"][0]["fg"], "#7aa2f7")
        self.assertEqual(wf["bindingConfidence"], "discovery_only")

        pop_wez = handle_post_popout({"adapter": "wezterm", "paneId": "7"}, registry=reg)
        self.assertTrue(pop_wez["ok"])
        self.assertEqual(pop_wez["mode"], "focused_external")
        self.assertIn(["/mock/wezterm", "cli", "activate-pane", "--pane-id", "7"], wez_calls)

        # tmux frame + safe attach_command popout
        tf = handle_get_frame("tmux", "%4", registry=reg)
        self.assertTrue(tf["ok"])
        self.assertEqual(tf["plainText"], "tmux line ok")
        pop_tmux = handle_post_popout({"adapter": "tmux", "paneId": "%4"}, registry=reg)
        self.assertTrue(pop_tmux["ok"])
        self.assertEqual(pop_tmux["mode"], "attach_command")
        self.assertEqual(pop_tmux["command"], "tmux attach-session -t dev-team")

        # Zellij honest bounded capability + attach_command popout
        z_cap = next(a for a in discovered["adapters"] if a["id"] == "zellij")
        self.assertTrue(z_cap["canDiscover"])
        self.assertFalse(z_cap["canObserveFrame"])
        self.assertTrue(z_cap["canPopOut"])
        self.assertTrue(len(z_cap["unsupportedNotes"]) >= 1)

        zf = handle_get_frame("zellij", "alpha-session", registry=reg)
        self.assertFalse(zf["ok"])
        self.assertFalse(zf["stale"])
        self.assertEqual(zf["attachCommand"], "zellij attach alpha-session")

        pop_z = handle_post_popout({"adapter": "zellij", "paneId": "alpha-session"}, registry=reg)
        self.assertTrue(pop_z["ok"])
        self.assertEqual(pop_z["mode"], "attach_command")
        self.assertEqual(pop_z["command"], "zellij attach alpha-session")

    def test_strict_popout_validation_rejects_injection_and_unknown_panes(self) -> None:
        called_popout = False

        def wez_runner(argv: list[str], _timeout: float) -> tuple[int, str, str]:
            nonlocal called_popout
            if argv[1:3] == ["cli", "activate-pane"]:
                called_popout = True
            if argv[1:] == ["cli", "list", "--format", "json"]:
                return 0, json.dumps(
                    [{"window_id": 0, "tab_id": 0, "pane_id": 3, "title": "zsh", "cwd": "file:///tmp"}]
                ), ""
            return 0, "wezterm 2026\n", ""

        reg = MuxDiscoveryRegistry(
            [WezTermAdapter(binary_override="/mock/wezterm", cmd_runner=wez_runner)],
            cache_ttl_s=0.0,
        )

        malicious_payloads = [
            {"adapter": "wezterm", "paneId": "3; rm -rf /"},
            {"adapter": "wezterm", "paneId": "3 && open -a Calculator"},
            {"adapter": "wezterm", "paneId": "$(whoami)"},
            {"adapter": "wezterm", "paneId": "3\nid"},
            {"adapter": "wezterm", "paneId": "999"},  # undiscovered integer
            {"adapter": "unknown;ls", "paneId": "3"},
            {"adapter": "wezterm", "paneId": ""},
            {"adapter": "", "paneId": "3"},
        ]
        for payload in malicious_payloads:
            res = handle_post_popout(payload, registry=reg)
            self.assertFalse(res["ok"], f"Expected rejection for {payload!r}")
        self.assertFalse(called_popout, "No subprocess popout should ever run for invalid input")

    def test_sse_stream_emits_initial_resync_diff_only_heartbeat_and_reconnect_resync(self) -> None:
        frame_state = {"text": "\x1b[32mFrame A\x1b[0m", "reads": 0}

        def tmux_runner(argv: list[str], _timeout: float) -> tuple[int, str, str]:
            if argv[1:] == ["-V"]:
                return 0, "tmux 3.8\n", ""
            if argv[1:3] == ["list-panes", "-a"]:
                return 0, "work\t0\t%1\tcodex\t/tmp\t1\t100\t120\t40\n", ""
            if argv[1:3] == ["capture-pane", "-p"]:
                frame_state["reads"] += 1
                if frame_state["reads"] == 3:
                    frame_state["text"] = "\x1b[33mFrame B updated\x1b[0m"
                return 0, frame_state["text"], ""
            return 1, "", ""

        reg = MuxDiscoveryRegistry(
            [TmuxAdapter(binary_override="/mock/tmux", cmd_runner=tmux_runner)],
            cache_ttl_s=0.0,
        )

        # First connection: receives Frame A immediately, skips unchanged tick 2, receives Frame B on change, then heartbeat
        stop1 = threading.Event()
        gen1 = iter_frame_sse(
            "tmux",
            "%1",
            stop_event=stop1,
            poll_interval_s=0.05,
            heartbeat_interval_s=0.2,
            registry=reg,
        )

        ev1, data1 = _parse_sse_chunk(next(gen1))
        self.assertEqual(ev1, "frame")
        self.assertTrue(data1["ok"])
        self.assertEqual(data1["plainText"], "Frame A")

        ev2, data2 = _parse_sse_chunk(next(gen1))
        self.assertEqual(ev2, "frame")
        self.assertEqual(data2["plainText"], "Frame B updated")

        ev3, data3 = _parse_sse_chunk(next(gen1))
        self.assertEqual(ev3, "heartbeat")
        self.assertEqual(data3["paneId"], "%1")
        stop1.set()
        gen1.close()

        # Reconnect: receives immediate full-frame resync of latest Frame B
        stop2 = threading.Event()
        gen2 = iter_frame_sse(
            "tmux",
            "%1",
            stop_event=stop2,
            poll_interval_s=0.05,
            heartbeat_interval_s=1.0,
            registry=reg,
        )
        ev_re, data_re = _parse_sse_chunk(next(gen2))
        self.assertEqual(ev_re, "frame")
        self.assertEqual(data_re["plainText"], "Frame B updated")
        stop2.set()
        gen2.close()

    def test_sse_stream_detects_mid_stream_pane_restart_and_disappearance(self) -> None:
        state = {"term_id": "term_init_1", "include_p1": True, "calls": 0}

        def herdr_runner(argv: list[str], _timeout: float) -> tuple[int, str, str]:
            if argv[1:] == ["--version"]:
                return 0, "herdr 0.9.5\n", ""
            if argv[1:3] == ["api", "snapshot"]:
                state["calls"] += 1
                if state["calls"] >= 3:
                    state["term_id"] = "term_restarted_2"
                return 0, self._make_herdr_snapshot(
                    term_id=state["term_id"], include_p1=state["include_p1"]
                ), ""
            if argv[1:3] == ["pane", "read"]:
                return 0, "\x1b[32mLive pane\x1b[0m\n", ""
            return 1, "", ""

        reg = MuxDiscoveryRegistry(
            [HerdrAdapter(binary_override="/mock/herdr", cmd_runner=herdr_runner)],
            cache_ttl_s=0.0,
        )
        stop = threading.Event()
        gen = iter_frame_sse(
            "herdr",
            "w18:p1V",
            stop_event=stop,
            poll_interval_s=0.05,
            heartbeat_interval_s=2.0,
            registry=reg,
        )
        ev1, d1 = _parse_sse_chunk(next(gen))
        self.assertEqual(ev1, "frame")
        self.assertTrue(d1["ok"])
        self.assertFalse(d1["stale"])

        # Mid-stream pane restart MUST emit stale=True frame immediately!
        ev2, d2 = _parse_sse_chunk(next(gen))
        self.assertEqual(ev2, "frame")
        self.assertFalse(d2["ok"])
        self.assertTrue(d2["stale"])
        self.assertIn("restarted", d2.get("error", ""))
        stop.set()
        gen.close()

    def test_missing_binary_and_stopped_server_graceful_degradation(self) -> None:
        def stopped_runner(argv: list[str], _timeout: float) -> tuple[int, str, str]:
            if argv[1:] in (["--version"], ["-V"]):
                return 0, "1.0.0\n", ""
            return 1, "", "server not running"

        herdr_down = HerdrAdapter(binary_override="/mock/herdr", cmd_runner=stopped_runner)
        wez_missing = WezTermAdapter(binary_override="/definitely/missing/wezterm", cmd_runner=stopped_runner)
        tmux_down = TmuxAdapter(binary_override="/mock/tmux", cmd_runner=stopped_runner)
        zellij_missing = ZellijAdapter(binary_override="/definitely/missing/zellij", cmd_runner=stopped_runner)

        # Force missing path behavior by returning None from _binary for missing overrides
        wez_missing._binary = lambda: None  # type: ignore[method-assign]
        zellij_missing._binary = lambda: None  # type: ignore[method-assign]

        reg = MuxDiscoveryRegistry(
            [herdr_down, wez_missing, tmux_down, zellij_missing],
            cache_ttl_s=0.0,
        )
        res = handle_get_adapters(registry=reg)
        self.assertTrue(res["ok"])
        self.assertEqual(res["panes"], [])
        by_id = {a["id"]: a for a in res["adapters"]}
        self.assertEqual(by_id["herdr"]["status"], "available_no_server")
        self.assertEqual(by_id["wezterm"]["status"], "not_installed")
        self.assertEqual(by_id["tmux"]["status"], "available_no_server")
        self.assertEqual(by_id["zellij"]["status"], "not_installed")
        self.assertEqual(res["preferredAdapter"], "herdr")


class TestLiveReadOnlyDiscovery(unittest.TestCase):
    """Strictly read-only smoke test against installed local mux binaries (zero mutations)."""

    def test_live_readonly_discovery_and_observation(self) -> None:
        res = handle_get_adapters(force_refresh=True)
        self.assertTrue(res["ok"])
        self.assertIsInstance(res["adapters"], list)
        self.assertIsInstance(res["panes"], list)
        self.assertIn(res["preferredAdapter"], {"herdr", "wezterm", "tmux", "zellij"})

        adapter_ids = {a["id"] for a in res["adapters"]}
        self.assertEqual(adapter_ids, {"herdr", "wezterm", "tmux", "zellij"})

        # If Herdr is installed and running with panes, verify read-only frame observation
        if resolve_herdr_binary():
            herdr_panes = [p for p in res["panes"] if p["adapter"] == "herdr"]
            if herdr_panes:
                sample = herdr_panes[0]
                frame = handle_get_frame("herdr", sample["paneId"], camera_safe=True)
                self.assertTrue(frame["ok"])
                self.assertEqual(frame["mode"], "observe_only")
                self.assertFalse(frame["stale"])
                self.assertIsInstance(frame["lines"], list)
                self.assertIn(frame["bindingConfidence"], {"exact_session", "discovery_only", "unbound"})
                # Verify invalid pane rejection does not touch any running pane
                bad_pop = handle_post_popout({"adapter": "herdr", "paneId": "w999:nonexistent_pane"})
                self.assertFalse(bad_pop["ok"])

        # If WezTerm has live panes, verify read-only snapshot observation without focusing/mutating
        wez_panes = [p for p in res["panes"] if p["adapter"] == "wezterm"]
        if wez_panes:
            sample = wez_panes[0]
            frame = handle_get_frame("wezterm", sample["paneId"], camera_safe=True)
            self.assertTrue(frame["ok"])
            self.assertEqual(frame["mode"], "observe_only")
            self.assertFalse(frame["stale"])
            self.assertNotIn("\x1b]8;", frame["ansiText"])
            self.assertNotIn("\x1b]52;", frame["ansiText"])


if __name__ == "__main__":
    unittest.main()
