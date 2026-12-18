"""HTTP and SSE endpoint handlers for modular Bring-Your-Own-Terminal observation.

Called directly by `v2/inspector/server.py`:
- `handle_get_adapters()` -> GET /api/terminal/adapters
- `handle_get_frame(adapter, pane_id, camera_safe)` -> GET /api/terminal/frame
- `iter_frame_sse(adapter, pane_id, camera_safe, stop_event)` -> GET /api/terminal/stream
- `handle_post_popout(payload)` -> POST /api/terminal/popout
"""

from __future__ import annotations

import json
import re
import threading
import time
from collections.abc import Iterator
from typing import Any

from .adapters import TerminalFrame, utc_now_iso
from .muxDiscovery import MuxDiscoveryRegistry, get_default_registry

# Strict allowlist characters for adapter and pane IDs before adapter-specific validation.
_SAFE_ADAPTER_RE = re.compile(r"^[a-z0-9_-]{1,32}$")
_FORBIDDEN_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f;|&$`<>\\\"'\s]")


def _format_sse(event: str, payload: dict[str, Any]) -> str:
    return f"event: {event}\ndata: {json.dumps(payload, separators=(',', ':'))}\n\n"


def handle_get_adapters(
    *,
    camera_safe: bool = False,
    force_refresh: bool = False,
    registry: MuxDiscoveryRegistry | None = None,
) -> dict[str, Any]:
    """Return all installed/available terminal adapters and live discovered panes."""
    reg = registry or get_default_registry()
    return reg.discover_all(force_refresh=force_refresh, camera_safe=camera_safe)


def handle_get_frame(
    adapter: str,
    pane_id: str,
    camera_safe: bool = False,
    *,
    expected_generation: str | None = None,
    registry: MuxDiscoveryRegistry | None = None,
) -> dict[str, Any]:
    """Return a single ANSI-sanitized observational frame for one discovered pane."""
    reg = registry or get_default_registry()
    adapter_key = (adapter or "").strip().lower()
    pane_key = (pane_id or "").strip()

    if not adapter_key or not _SAFE_ADAPTER_RE.fullmatch(adapter_key):
        return TerminalFrame(
            ok=False,
            adapter=adapter_key,
            pane_id=pane_key,
            stale=True,
            observed_at_utc=utc_now_iso(),
            error="Invalid or missing terminal adapter name.",
        ).to_dict()

    adapter_obj = reg.get_adapter(adapter_key)
    if adapter_obj is None:
        return TerminalFrame(
            ok=False,
            adapter=adapter_key,
            pane_id=pane_key,
            stale=True,
            observed_at_utc=utc_now_iso(),
            error=f"Unknown terminal adapter '{adapter_key}'.",
        ).to_dict()

    if not pane_key or _FORBIDDEN_CONTROL_RE.search(pane_key):
        return TerminalFrame(
            ok=False,
            adapter=adapter_key,
            pane_id=pane_key,
            stale=True,
            observed_at_utc=utc_now_iso(),
            error="Invalid or missing paneId.",
        ).to_dict()

    frame = adapter_obj.observe_frame(
        pane_key,
        camera_safe=camera_safe,
        expected_generation=expected_generation,
    )
    return frame.to_dict()


def iter_frame_sse(
    adapter: str,
    pane_id: str,
    camera_safe: bool = False,
    stop_event: threading.Event | None = None,
    *,
    poll_interval_s: float = 0.75,
    heartbeat_interval_s: float = 15.0,
    expected_generation: str | None = None,
    registry: MuxDiscoveryRegistry | None = None,
) -> Iterator[str]:
    """Stream SSE frame updates only when frame hash/state changes, with full resync on connect."""
    reg = registry or get_default_registry()
    poll_s = max(0.05, float(poll_interval_s))
    heartbeat_s = max(0.2, float(heartbeat_interval_s))
    local_stop = stop_event or threading.Event()

    # Initial full-frame resync immediately upon connect/reconnect.
    initial = handle_get_frame(
        adapter,
        pane_id,
        camera_safe=camera_safe,
        expected_generation=expected_generation,
        registry=reg,
    )
    yield _format_sse("frame", initial)

    # Lock stream to the initial observed generation so mid-stream pane restarts emit stale cleanly.
    pinned_generation = expected_generation or (
        initial.get("paneGeneration") if initial.get("ok") and initial.get("paneGeneration") else None
    )
    last_signature = (
        initial.get("ok"),
        initial.get("stale"),
        initial.get("frameHash"),
        initial.get("paneGeneration"),
        initial.get("agentState"),
        initial.get("error"),
    )
    last_emit_mono = time.monotonic()

    while not local_stop.is_set():
        if local_stop.wait(poll_s):
            break

        current = handle_get_frame(
            adapter,
            pane_id,
            camera_safe=camera_safe,
            expected_generation=pinned_generation,
            registry=reg,
        )
        sig = (
            current.get("ok"),
            current.get("stale"),
            current.get("frameHash"),
            current.get("paneGeneration"),
            current.get("agentState"),
            current.get("error"),
        )
        now_mono = time.monotonic()
        if sig != last_signature:
            last_signature = sig
            last_emit_mono = now_mono
            yield _format_sse("frame", current)
        elif (now_mono - last_emit_mono) >= heartbeat_s:
            last_emit_mono = now_mono
            yield _format_sse(
                "heartbeat",
                {
                    "ts": int(time.time() * 1000),
                    "observedAtUtc": utc_now_iso(),
                    "adapter": adapter,
                    "paneId": pane_id,
                    "stale": bool(current.get("stale")),
                    "frameAgeMs": current.get("frameAgeMs", 0),
                },
            )


def handle_post_popout(
    payload: dict[str, Any],
    *,
    registry: MuxDiscoveryRegistry | None = None,
) -> dict[str, Any]:
    """Validate {adapter, paneId} against live discovered panes and run safe pop-out."""
    if not isinstance(payload, dict):
        return {"ok": False, "error": "Request body must be a JSON object."}

    raw_adapter = payload.get("adapter")
    raw_pane_id = payload.get("paneId") if "paneId" in payload else payload.get("pane_id")

    if not isinstance(raw_adapter, str) or not raw_adapter.strip():
        return {"ok": False, "error": "Field 'adapter' must be a non-empty string."}
    if isinstance(raw_pane_id, int) and not isinstance(raw_pane_id, bool):
        pane_id = str(raw_pane_id)
    elif isinstance(raw_pane_id, str):
        pane_id = raw_pane_id.strip()
    else:
        return {"ok": False, "error": "Field 'paneId' must be a non-empty string or integer."}

    adapter_key = raw_adapter.strip().lower()
    if not _SAFE_ADAPTER_RE.fullmatch(adapter_key):
        return {"ok": False, "error": f"Invalid adapter name '{adapter_key}'."}
    if not pane_id or len(pane_id) > 128 or _FORBIDDEN_CONTROL_RE.search(pane_id):
        return {
            "ok": False,
            "error": "Rejected unsafe paneId containing forbidden characters or whitespace.",
        }

    reg = registry or get_default_registry()
    adapter_obj = reg.get_adapter(adapter_key)
    if adapter_obj is None:
        return {"ok": False, "error": f"Unknown terminal adapter '{adapter_key}'."}

    # Always validate against a fresh live discovery snapshot so stale or forged IDs are rejected.
    try:
        live_panes = adapter_obj.discover_panes()
    except Exception as exc:
        return {"ok": False, "error": f"Failed to discover live panes for '{adapter_key}': {exc}"}

    if not any(p.pane_id == pane_id for p in live_panes):
        return {
            "ok": False,
            "error": f"Pane '{pane_id}' was not found in live discovered '{adapter_key}' panes.",
        }

    return adapter_obj.popout_pane(pane_id, live_panes)
