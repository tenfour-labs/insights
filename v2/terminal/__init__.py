"""Modular Bring-Your-Own-Terminal adapter package for TF Insights."""

from .adapters import (
    AdapterCapabilities,
    TerminalFrame,
    TerminalMuxAdapter,
    TerminalPaneInfo,
    mask_camera_safe_text,
    sanitize_terminal_frame,
)
from .herdrAdapter import HerdrAdapter
from .muxDiscovery import MuxDiscoveryRegistry, get_default_registry
from .terminalApi import (
    handle_get_adapters,
    handle_get_frame,
    handle_post_popout,
    iter_frame_sse,
)
from .weztermAdapter import TmuxAdapter, WezTermAdapter, ZellijAdapter

__all__ = [
    "AdapterCapabilities",
    "HerdrAdapter",
    "MuxDiscoveryRegistry",
    "TerminalFrame",
    "TerminalMuxAdapter",
    "TerminalPaneInfo",
    "TmuxAdapter",
    "WezTermAdapter",
    "ZellijAdapter",
    "get_default_registry",
    "handle_get_adapters",
    "handle_get_frame",
    "handle_post_popout",
    "iter_frame_sse",
    "mask_camera_safe_text",
    "sanitize_terminal_frame",
]
