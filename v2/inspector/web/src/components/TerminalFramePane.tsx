import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  Check,
  Copy,
  ExternalLink,
  Folder,
  RefreshCw,
  Terminal,
} from "lucide-react";
import {
  fetchTerminalAdapters,
  fetchTerminalFrame,
  popoutTerminalPane,
  terminalStreamUrl,
} from "../api";
import type {
  TerminalAdapterInfo,
  TerminalFrameResponse,
  TerminalPaneInfo,
  TerminalStructuredLine,
  TerminalStyledSegment,
} from "../types";
import { Tip } from "./Tooltip";

interface Props {
  preferredSessionId?: string | null;
  preferredAdapter?: string | null;
  preferredPaneId?: string | null;
  cameraSafe?: boolean;
  showLabels?: boolean;
  headerRightExtra?: React.ReactNode;
}

const ANSI_FG_MAP: Record<string, string> = {
  "30": "#555B66",
  "31": "#FFA89B",
  "32": "#8FD0B9",
  "33": "#E0A96D",
  "34": "#A2B3FE",
  "35": "#C8A8F0",
  "36": "#82D1E5",
  "37": "#E3E6EE",
  "90": "#7B8290",
  "91": "#FF8096",
  "92": "#9FE5CB",
  "93": "#F0C38E",
  "94": "#B8C6FF",
  "95": "#D9C1F8",
  "96": "#9EE2F2",
  "97": "#FFFFFF",
};

function parseSafeAnsiLine(raw: string): TerminalStyledSegment[] {
  const parts = raw.split(/(\x1b\[[0-9;]*m)/);
  let fg: string | null = null;
  let bold = false;
  let dim = false;
  const out: TerminalStyledSegment[] = [];

  for (const part of parts) {
    if (!part) continue;
    if (part.startsWith("\x1b[") && part.endsWith("m")) {
      const codes = part.slice(2, -1).split(";").filter(Boolean);
      if (codes.length === 0 || codes.includes("0")) {
        fg = null;
        bold = false;
        dim = false;
      }
      for (const c of codes) {
        if (c === "1") bold = true;
        else if (c === "2") dim = true;
        else if (c === "22") {
          bold = false;
          dim = false;
        } else if (c === "39") fg = null;
        else if (ANSI_FG_MAP[c]) fg = ANSI_FG_MAP[c];
      }
      continue;
    }
    out.push({ text: part, fg, bold, dim });
  }
  return out;
}

function resolveSegmentColor(color: string | null | undefined): string | undefined {
  if (!color) return undefined;
  const trimmed = color.trim();
  if (trimmed.startsWith("#") || trimmed.startsWith("rgb")) return trimmed;
  if (ANSI_FG_MAP[trimmed]) return ANSI_FG_MAP[trimmed];
  const named: Record<string, string> = {
    red: "#FFA89B",
    green: "#8FD0B9",
    yellow: "#E0A96D",
    blue: "#A2B3FE",
    magenta: "#C8A8F0",
    cyan: "#82D1E5",
    white: "#F4F6FA",
    gray: "#8F96A3",
    bright_red: "#FF8096",
    bright_green: "#9FE5CB",
    bright_yellow: "#F0C38E",
    bright_blue: "#B8C6FF",
    bright_cyan: "#9EE2F2",
  };
  return named[trimmed.toLowerCase()];
}

function formatAge(ms: number | null | undefined): string {
  if (ms == null || ms < 0) return "live";
  if (ms < 1000) return "<1s";
  const s = Math.round(ms / 1000);
  if (s < 60) return `${s}s`;
  return `${Math.floor(s / 60)}m`;
}

function maskCwd(cwd: string | null | undefined, cameraSafe: boolean): string {
  if (!cwd) return "";
  if (!cameraSafe) return cwd;
  const parts = cwd.split("/").filter(Boolean);
  return parts.length > 0 ? `~/workspace/${parts[parts.length - 1]}` : "~/workspace";
}

export const TerminalFramePane: React.FC<Props> = ({
  preferredSessionId,
  preferredAdapter,
  preferredPaneId,
  cameraSafe = false,
  showLabels = false,
  headerRightExtra,
}) => {
  const [adapters, setAdapters] = useState<TerminalAdapterInfo[]>([]);
  const [panes, setPanes] = useState<TerminalPaneInfo[]>([]);
  const [selectedAdapter, setSelectedAdapter] = useState<string>("");
  const [selectedPaneId, setSelectedPaneId] = useState<string>("");
  const [frame, setFrame] = useState<TerminalFrameResponse | null>(null);
  const [loading, setLoading] = useState(true);
  const [streamConnected, setStreamConnected] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const [popoutStatus, setPopoutStatus] = useState<string | null>(null);
  const [copiedCmd, setCopiedCmd] = useState(false);
  const [followTerm, setFollowTerm] = useState(true);
  const bodyRef = useRef<HTMLDivElement | null>(null);

  const discover = useCallback(
    async (refresh = false, signal?: AbortSignal) => {
      setLoading(true);
      setError(null);
      try {
        const res = await fetchTerminalAdapters({ cameraSafe, refresh }, signal);
        setAdapters(res.adapters || []);
        const discoveredPanes = res.panes || [];
        setPanes(discoveredPanes);

        setSelectedAdapter((curAdapter) => {
          if (preferredAdapter && (res.adapters || []).some((a) => a.id === preferredAdapter)) {
            return preferredAdapter;
          }
          if (curAdapter && (res.adapters || []).some((a) => a.id === curAdapter)) {
            return curAdapter;
          }
          return (
            res.preferredAdapter ||
            discoveredPanes[0]?.adapter ||
            (res.adapters || []).find((a) => a.installed)?.id ||
            (res.adapters || [])[0]?.id ||
            "herdr"
          );
        });
      } catch (e) {
        if ((e as Error).name !== "AbortError") {
          setError(`Terminal adapters offline: ${String(e)}`);
        }
      } finally {
        if (!signal?.aborted) setLoading(false);
      }
    },
    [cameraSafe]
  );

  useEffect(() => {
    const ac = new AbortController();
    void discover(false, ac.signal);
    return () => ac.abort();
  }, [discover]);

  const adapterPanes = useMemo(
    () => panes.filter((p) => !selectedAdapter || p.adapter === selectedAdapter),
    [panes, selectedAdapter]
  );

  // Pick best pane whenever adapter or preferredSessionId changes
  useEffect(() => {
    if (adapterPanes.length === 0) {
      setSelectedPaneId("");
      setFrame(null);
      return;
    }
    if (preferredPaneId) {
      const byPane = adapterPanes.find((p) => p.paneId === preferredPaneId);
      if (byPane) {
        setSelectedPaneId(byPane.paneId);
        return;
      }
    }
    if (preferredSessionId) {
      const exact = adapterPanes.find((p) => p.providerSessionId === preferredSessionId);
      if (exact) {
        setSelectedPaneId(exact.paneId);
        return;
      }
    }
    setSelectedPaneId((cur) =>
      cur && adapterPanes.some((p) => p.paneId === cur) ? cur : adapterPanes[0].paneId
    );
  }, [adapterPanes, preferredPaneId, preferredSessionId]);

  // Initial snapshot + SSE stream with disconnect/reconnect resync
  useEffect(() => {
    if (!selectedAdapter || !selectedPaneId) return;
    let cancelled = false;
    let es: EventSource | null = null;
    let retryTimer: number | null = null;

    const ac = new AbortController();
    fetchTerminalFrame(selectedAdapter, selectedPaneId, cameraSafe, ac.signal)
      .then((snap) => {
        if (!cancelled) {
          setFrame(snap);
          setError(snap.error || null);
        }
      })
      .catch((e) => {
        if (!cancelled && (e as Error).name !== "AbortError") {
          setError(String(e));
        }
      });

    const connectSse = () => {
      if (cancelled) return;
      const url = terminalStreamUrl(selectedAdapter, selectedPaneId, cameraSafe);
      es = new EventSource(url);
      es.onopen = () => {
        if (!cancelled) setStreamConnected(true);
      };
      es.addEventListener("frame", (ev) => {
        if (cancelled) return;
        try {
          const next = JSON.parse((ev as MessageEvent).data) as TerminalFrameResponse;
          setFrame(next);
          setError(next.error || null);
        } catch {
          // Ignore malformed chunk
        }
      });
      es.addEventListener("heartbeat", (ev) => {
        if (cancelled) return;
        try {
          const hb = JSON.parse((ev as MessageEvent).data) as {
            frameAgeMs?: number;
            stale?: boolean;
          };
          setFrame((cur) =>
            cur
              ? {
                  ...cur,
                  frameAgeMs: hb.frameAgeMs ?? cur.frameAgeMs,
                  stale: hb.stale ?? cur.stale,
                }
              : cur
          );
        } catch {
          // Ignore malformed heartbeat
        }
      });
      es.onerror = () => {
        if (cancelled) return;
        setStreamConnected(false);
        es?.close();
        es = null;
        retryTimer = window.setTimeout(connectSse, 2400);
      };
    };

    connectSse();

    return () => {
      cancelled = true;
      ac.abort();
      setStreamConnected(false);
      if (retryTimer !== null) window.clearTimeout(retryTimer);
      es?.close();
    };
  }, [selectedAdapter, selectedPaneId, cameraSafe]);

  const activeAdapterInfo = useMemo(
    () => adapters.find((a) => a.id === selectedAdapter) || null,
    [adapters, selectedAdapter]
  );

  const renderedLines = useMemo(() => {
    if (!frame) return [];
    if (Array.isArray(frame.lines) && frame.lines.length > 0) {
      return frame.lines.map((ln) => {
        if (typeof ln === "string") return parseSafeAnsiLine(ln);
        const structured = ln as TerminalStructuredLine;
        if (Array.isArray(structured.segments) && structured.segments.length > 0) {
          return structured.segments;
        }
        return parseSafeAnsiLine(structured.text || "");
      });
    }
    if (frame.ansiText) {
      return frame.ansiText.split("\n").map((ln) => parseSafeAnsiLine(ln));
    }
    return [];
  }, [frame]);

  useEffect(() => {
    if (!followTerm || !bodyRef.current) return;
    bodyRef.current.scrollTop = bodyRef.current.scrollHeight;
  }, [renderedLines, followTerm]);

  const activeAdapters = useMemo(() => {
    const withPanes = adapters.filter(
      (a) => a.installed && (panes.some((p) => p.adapter === a.id) || a.id === selectedAdapter)
    );
    return withPanes.length > 0 ? withPanes : adapters.filter((a) => a.installed);
  }, [adapters, panes, selectedAdapter]);

  const handlePopout = async () => {
    if (!selectedAdapter || !selectedPaneId) return;
    setPopoutStatus(null);
    try {
      const res = await popoutTerminalPane(selectedAdapter, selectedPaneId);
      if (res.ok && res.mode === "focused_external") {
        setPopoutStatus(res.message || `Focused in ${activeAdapterInfo?.name || selectedAdapter}`);
      } else if (res.command) {
        void navigator.clipboard?.writeText(res.command);
        setCopiedCmd(true);
        setPopoutStatus(`Copied: ${res.command}`);
        window.setTimeout(() => setCopiedCmd(false), 2000);
      } else if (res.ok) {
        setPopoutStatus(res.message || `Focused in ${activeAdapterInfo?.name || selectedAdapter}`);
      } else {
        setPopoutStatus(res.error || "External focus unavailable");
      }
    } catch (e) {
      if (frame?.attachCommand) {
        void navigator.clipboard?.writeText(frame.attachCommand);
        setCopiedCmd(true);
        setPopoutStatus(`Copied: ${frame.attachCommand}`);
        window.setTimeout(() => setCopiedCmd(false), 2000);
      } else {
        setPopoutStatus(String(e));
      }
    }
  };

  const popoutLabel =
    selectedAdapter === "wezterm" || selectedAdapter === "herdr"
      ? "Pop out to WezTerm"
      : frame?.attachCommand
      ? `Copy ${activeAdapterInfo?.name || selectedAdapter} attach`
      : `Focus in ${activeAdapterInfo?.name || selectedAdapter}`;

  return (
    <div className="term-pane">
      {/* Header: Adapter Switcher + Observe Only Badge */}
      <div className="term-head">
        <div className="sv-phead-left">
          <Terminal size={15} strokeWidth={1.75} />
          <h2 className="sv-panel-title">{activeAdapterInfo?.name || "Herdr"}</h2>
          <Tip
            title="Read-Only Observation"
            detail="TF Insights never sends keystrokes or resizes your active terminal panes"
          >
            <span className="sv-quiet-chip">Observe only</span>
          </Tip>
        </div>

        <div className="sv-phead-right">
          {activeAdapters.length > 1 && (
            <div className="term-adapter-bar">
              {activeAdapters.map((a) => (
                <Tip
                  key={a.id}
                  title={`${a.name}${a.version ? ` (${a.version})` : ""}`}
                  detail={`${a.status} · observe: ${a.canObserveFrame ? "yes" : "no"}, popout: ${a.canPopOut ? "yes" : "no"}`}
                >
                  <button
                    type="button"
                    className={`term-adapter-pill ${selectedAdapter === a.id ? "is-active" : ""}`}
                    onClick={() => setSelectedAdapter(a.id)}
                  >
                    <span className="sv-inline-dot is-jade" />
                    <span>{a.name}</span>
                  </button>
                </Tip>
              ))}
            </div>
          )}

          <button
            type="button"
            className={`sv-mini-ic-btn ${followTerm ? "is-active" : ""}`}
            aria-pressed={followTerm}
            title={followTerm ? "Following latest terminal output (click to pause)" : "Jump to live terminal bottom"}
            onClick={() => {
              setFollowTerm((v) => {
                const next = !v;
                if (next && bodyRef.current) {
                  bodyRef.current.scrollTop = bodyRef.current.scrollHeight;
                }
                return next;
              });
            }}
          >
            <span className={`sv-inline-dot ${followTerm && streamConnected ? "is-jade" : "is-brass"}`} />
            <span>{followTerm ? "Follow" : "Paused"}</span>
          </button>

          <Tip title="Refresh Panes" detail="Rediscover active terminal mux adapters and panes">
            <button
              type="button"
              className="sv-mini-ic-btn"
              onClick={() => void discover(true)}
              aria-label="Refresh terminal panes"
            >
              <RefreshCw size={13} className={loading ? "sv-spin" : ""} />
              {showLabels && <span className="sv-ic-label">Refresh</span>}
            </button>
          </Tip>

          {headerRightExtra}
        </div>
      </div>

      {/* Sub-bar: cwd + pane selector + freshness */}
      <div className="term-sub">
        <div className="term-cwd">
          <Folder size={13} strokeWidth={1.7} />
          <span className="code-mono">
            {maskCwd(frame?.cwd || adapterPanes[0]?.cwd, cameraSafe) || "No active pane"}
          </span>
        </div>

        <div className="term-sub-right">
          {adapterPanes.length > 1 && (
            <select
              className="term-pane-select"
              value={selectedPaneId}
              onChange={(e) => setSelectedPaneId(e.target.value)}
              aria-label="Select observed terminal pane"
            >
              {adapterPanes.map((p) => (
                <option key={p.paneId} value={p.paneId}>
                  {p.title || p.paneId}
                </option>
              ))}
            </select>
          )}

          {frame && (
            <Tip
              title={frame.stale ? "Pane Stale or Exited" : "Observed Terminal Frame"}
              detail={`Binding: ${frame.bindingConfidence || "discovery_only"} · Stream: ${streamConnected ? "connected" : "snapshot"}`}
              meta={frame.providerSessionId ? `session ${frame.providerSessionId}` : undefined}
            >
              <span className="term-age num">
                <span
                  className={`sv-inline-dot ${
                    frame.stale ? "is-brass" : streamConnected ? "is-jade" : "is-muted"
                  }`}
                />
                <span>{frame.stale ? "Stale" : formatAge(frame.frameAgeMs)}</span>
              </span>
            </Tip>
          )}
        </div>
      </div>

      {/* Pitch-Black Observational Frame Inset */}
      <div
        ref={bodyRef}
        className="term-body code-mono"
        onScroll={(e) => {
          const el = e.currentTarget;
          const nearBottom = el.scrollHeight - el.scrollTop - el.clientHeight < 40;
          if (!nearBottom && followTerm) setFollowTerm(false);
          else if (nearBottom && !followTerm) setFollowTerm(true);
        }}
      >
        {error && !frame ? (
          <div className="term-empty">{error}</div>
        ) : !frame && loading ? (
          <div className="term-empty">Discovering live terminal panes...</div>
        ) : !frame || renderedLines.length === 0 ? (
          <div className="term-empty">
            No live terminal frame observed for {activeAdapterInfo?.name || selectedAdapter}.
            {activeAdapterInfo?.unsupportedNotes?.[0]
              ? ` ${activeAdapterInfo.unsupportedNotes[0]}`
              : ""}
          </div>
        ) : (
          <pre className="term-pre">
            {renderedLines.map((segs, lineIdx) => (
              <div key={lineIdx} className="term-line">
                {segs.length === 0
                  ? "\u00a0"
                  : segs.map((seg, segIdx) => {
                      const fg = resolveSegmentColor(seg.fg);
                      const bg = resolveSegmentColor(seg.bg);
                      const deco = [
                        seg.underline ? "underline" : "",
                        seg.strike ? "line-through" : "",
                      ]
                        .filter(Boolean)
                        .join(" ");
                      return (
                        <span
                          key={segIdx}
                          style={{
                            color: seg.inverse ? bg || "#000000" : fg,
                            backgroundColor: seg.inverse ? fg || "#F4F6FA" : bg,
                            fontWeight: seg.bold ? 600 : undefined,
                            opacity: seg.dim ? 0.65 : undefined,
                            fontStyle: seg.italic ? "italic" : undefined,
                            textDecoration: deco || undefined,
                          }}
                        >
                          {seg.text}
                        </span>
                      );
                    })}
              </div>
            ))}
          </pre>
        )}
      </div>

      {/* Footer: Pop-out / Focus / Copy Attach */}
      <div className="term-foot">
        {popoutStatus && <div className="term-popout-note code-mono">{popoutStatus}</div>}
        <Tip
          title={popoutLabel}
          detail="Opens or focuses the external terminal window; control stays in your terminal"
        >
          <button
            type="button"
            className="term-popout-btn"
            disabled={!selectedPaneId}
            onClick={() => void handlePopout()}
          >
            {copiedCmd ? (
              <Check size={14} />
            ) : frame?.attachCommand && !frame?.popoutSupported ? (
              <Copy size={14} />
            ) : (
              <ExternalLink size={14} />
            )}
            <span>{popoutLabel}</span>
          </button>
        </Tip>
      </div>
    </div>
  );
};
