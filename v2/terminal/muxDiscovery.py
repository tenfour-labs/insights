"""Unified modular terminal multiplexer discovery registry.

Manages pluggable terminal/mux adapters (Herdr, WezTerm, tmux, Zellij by
default) with short-TTL read-only discovery caching and preference selection.
"""

from __future__ import annotations

import threading
import time
from typing import Any

from .adapters import (
    AdapterCapabilities,
    TerminalMuxAdapter,
    TerminalPaneInfo,
    utc_now_iso,
)
from .herdrAdapter import HerdrAdapter
from .weztermAdapter import TmuxAdapter, WezTermAdapter, ZellijAdapter

_PREFERRED_ORDER: tuple[str, ...] = ("herdr", "wezterm", "tmux", "zellij")


class MuxDiscoveryRegistry:
    """Thread-safe registry of modular terminal/multiplexer adapters."""

    def __init__(
        self,
        adapters: list[TerminalMuxAdapter] | None = None,
        *,
        cache_ttl_s: float = 0.75,
    ) -> None:
        self._lock = threading.Lock()
        self._cache_ttl_s = max(0.0, cache_ttl_s)
        self._adapters: dict[str, TerminalMuxAdapter] = {}
        self._order: list[str] = []
        default_list = (
            adapters
            if adapters is not None
            else [
                HerdrAdapter(),
                WezTermAdapter(),
                TmuxAdapter(),
                ZellijAdapter(),
            ]
        )
        for adapter in default_list:
            self.register_adapter(adapter)
        self._cached_at: float = 0.0
        self._cached_snapshot: tuple[list[AdapterCapabilities], list[TerminalPaneInfo], str] | None = None

    def register_adapter(self, adapter: TerminalMuxAdapter) -> None:
        with self._lock:
            aid = adapter.adapter_id
            if aid not in self._adapters:
                self._order.append(aid)
            self._adapters[aid] = adapter
            self._cached_snapshot = None

    def get_adapter(self, adapter_id: str) -> TerminalMuxAdapter | None:
        if not adapter_id:
            return None
        with self._lock:
            return self._adapters.get(adapter_id.strip().lower())

    def list_adapter_ids(self) -> list[str]:
        with self._lock:
            return list(self._order)

    def _ordered_adapters(self) -> list[TerminalMuxAdapter]:
        with self._lock:
            return [self._adapters[aid] for aid in self._order if aid in self._adapters]

    @staticmethod
    def _choose_preferred(
        caps: list[AdapterCapabilities],
        panes: list[TerminalPaneInfo],
    ) -> str:
        pane_counts: dict[str, int] = {}
        for pane in panes:
            pane_counts[pane.adapter] = pane_counts.get(pane.adapter, 0) + 1

        caps_by_id = {c.id: c for c in caps}
        ordered_ids = list(_PREFERRED_ORDER) + [c.id for c in caps if c.id not in _PREFERRED_ORDER]

        # 1. Prefer an adapter that is ready, can observe frames, and has live panes.
        for aid in ordered_ids:
            cap = caps_by_id.get(aid)
            if cap and cap.status == "ready" and cap.can_observe_frame and pane_counts.get(aid, 0) > 0:
                return aid

        # 2. Next prefer any ready adapter with panes or sessions.
        for aid in ordered_ids:
            cap = caps_by_id.get(aid)
            if cap and cap.status == "ready" and pane_counts.get(aid, 0) > 0:
                return aid

        # 3. Next prefer any ready adapter even if currently 0 panes.
        for aid in ordered_ids:
            cap = caps_by_id.get(aid)
            if cap and cap.status == "ready":
                return aid

        # 4. Next prefer first installed adapter.
        for aid in ordered_ids:
            cap = caps_by_id.get(aid)
            if cap and cap.installed:
                return aid

        return caps[0].id if caps else "herdr"

    def discover_all(
        self,
        *,
        force_refresh: bool = False,
        camera_safe: bool = False,
    ) -> dict[str, Any]:
        now_mono = time.monotonic()
        with self._lock:
            if (
                not force_refresh
                and self._cached_snapshot is not None
                and self._cache_ttl_s > 0
                and (now_mono - self._cached_at) < self._cache_ttl_s
            ):
                caps, panes, observed_at = self._cached_snapshot
            else:
                caps = []
                panes = []
                observed_at = ""

        if not observed_at:
            adapters = self._ordered_adapters()
            caps = []
            panes = []
            for adapter in adapters:
                try:
                    cap = adapter.probe_capabilities()
                except Exception as exc:
                    cap = AdapterCapabilities(
                        id=adapter.adapter_id,
                        name=adapter.adapter_name,
                        installed=False,
                        status="error",
                        unsupported_notes=[f"Probe error: {exc}"],
                    )
                caps.append(cap)
                if cap.can_discover:
                    try:
                        found = adapter.discover_panes()
                        panes.extend(found)
                    except Exception:
                        pass
            observed_at = utc_now_iso()
            with self._lock:
                self._cached_at = time.monotonic()
                self._cached_snapshot = (caps, panes, observed_at)

        preferred = self._choose_preferred(caps, panes)
        return {
            "ok": True,
            "adapters": [c.to_dict() for c in caps],
            "panes": [p.to_dict(camera_safe=camera_safe) for p in panes],
            "preferredAdapter": preferred,
            "observedAtUtc": observed_at,
        }


_DEFAULT_REGISTRY_LOCK = threading.Lock()
_DEFAULT_REGISTRY: MuxDiscoveryRegistry | None = None


def get_default_registry() -> MuxDiscoveryRegistry:
    global _DEFAULT_REGISTRY
    with _DEFAULT_REGISTRY_LOCK:
        if _DEFAULT_REGISTRY is None:
            _DEFAULT_REGISTRY = MuxDiscoveryRegistry()
        return _DEFAULT_REGISTRY
