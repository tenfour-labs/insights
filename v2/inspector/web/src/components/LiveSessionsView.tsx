import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  Activity,
  ArrowDown,
  ArrowUp,
  ChevronDown,
  ChevronUp,
  Columns2,
  Cpu,
  ExternalLink,
  Eye,
  EyeOff,
  LayoutGrid,
  MessageSquarePlus,
  MessageSquareText,
  Pin,
  Radio,
  RefreshCw,
  ShieldAlert,
  Square,
  Terminal,
  Wrench,
  X,
} from "lucide-react";
import {
  fetchLiveSessions,
  fetchLiveSessionTail,
  fetchWatcherReturnDigest,
  interruptLiveSession,
  liveSessionStreamUrl,
  popoutTerminalPane,
  sendLiveSessionPrompt,
} from "../api";
import { PROVIDER_FAMILIES, shortModelTag } from "../brandAssets";
import type {
  LiveSessionEvent,
  LiveSessionsResponse,
  LiveSessionSummary,
  ProviderFamilyId,
  WatcherReturnDigestResponse,
} from "../types";
import { compactTimeSec, fmtNum } from "./Stamps";
import { Tip } from "./Tooltip";

interface Props {
  initialPaneId?: string | null;
  onInitialPaneConsumed?: () => void;
  onOpenSession: (product: string, sessionId: string) => void;
  onOpenTeamup: (rootId: string) => void;
  onNewChat?: () => void;
  onQueryMs?: (ms: number) => void;
  onLiveCountChange?: (liveCount: number) => void;
}

const WINDOWS: ReadonlyArray<readonly [number, string]> = [
  [30, "30m"],
  [240, "4h"],
  [1440, "24h"],
];

type TraceUnit = "prompt" | "reply" | "thinking" | "tool-call" | "tool-result" | "system" | "meta";

function fmtAge(sec: number): string {
  if (sec < 10) return "now";
  if (sec < 60) return `${Math.round(sec)}s`;
  if (sec < 3600) return `${Math.round(sec / 60)}m`;
  return `${(sec / 3600).toFixed(1)}h`;
}

function classifyLiveUnit(ev: LiveSessionEvent): TraceUnit {
  if (ev.kind === "thinking") return "thinking";
  if (ev.kind === "tool_call") return "tool-call";
  if (ev.kind === "tool_result" || ev.role === "tool") return "tool-result";
  if (
    ev.role === "system" ||
    ev.role === "developer" ||
    ev.kind === "system_prompt" ||
    ev.kind === "system_message" ||
    ev.kind === "context_injection" ||
    ev.kind === "compaction_summary"
  ) {
    return "system";
  }
  if (ev.role === "meta" || ev.kind === "meta" || ev.kind === "interrupt" || ev.kind === "feedback") {
    return "meta";
  }
  if (ev.role === "user") return "prompt";
  return "reply";
}

function kindTag(ev: LiveSessionEvent, unit: TraceUnit): string {
  if (ev.opaqueFields.length > 0 && !ev.text) return "Opaque Reasoning";
  switch (unit) {
    case "prompt":
      return "Prompt";
    case "reply":
      return "Reply";
    case "thinking":
      return "Reasoning";
    case "tool-call":
      return "Tool Call";
    case "tool-result":
      return "Tool Result";
    case "system":
      return ev.kind === "system_message" ? "System Message" : "System";
    case "meta":
      return ev.kind && ev.kind !== "meta" ? `Meta · ${ev.kind}` : "Meta";
  }
}

interface StreamPaneProps {
  session: LiveSessionSummary;
  compact?: boolean;
  cameraSafe: boolean;
  onOpenSession: (product: string, sessionId: string) => void;
  onOpenTeamup: (rootId: string) => void;
  onNewChat?: () => void;
  onUnpin?: () => void;
  onRefreshRoster?: () => void;
}

/**
 * Interactive live session stream: TenFour color-coded structured trace units + direct
 * Herdr/WezTerm CLI chat composer (zero passive terminal screen mirroring).
 */
const LiveTranscriptStream: React.FC<StreamPaneProps> = ({
  session,
  compact = false,
  cameraSafe,
  onOpenSession,
  onOpenTeamup,
  onNewChat,
  onUnpin,
  onRefreshRoster,
}) => {
  const [events, setEvents] = useState<LiveSessionEvent[]>([]);
  const [loading, setLoading] = useState(Boolean(session.transcriptPath));
  const [error, setError] = useState<string | null>(null);
  const [connected, setConnected] = useState(false);
  const [followLive, setFollowLive] = useState(true);
  const [unseenCount, setUnseenCount] = useState(0);
  const [showThinking, setShowThinking] = useState(true);
  const [showTools, setShowTools] = useState(true);
  const [showMessages, setShowMessages] = useState(true);
  const [showSystemMeta, setShowSystemMeta] = useState(true);

  const [draft, setDraft] = useState("");
  const [sending, setSending] = useState(false);
  const [interrupting, setInterrupting] = useState(false);
  const [composerFeedback, setComposerFeedback] = useState<{ ok: boolean; msg: string } | null>(null);

  const scrollRef = useRef<HTMLDivElement | null>(null);
  const inputRef = useRef<HTMLTextAreaElement | null>(null);
  const followRef = useRef(true);
  followRef.current = followLive;
  const programmaticUntilRef = useRef(0);
  const cursorLineRef = useRef(0);
  const cursorRef = useRef<string | null>(null);

  const snapToBottom = useCallback(() => {
    programmaticUntilRef.current = Date.now() + 350;
    window.requestAnimationFrame(() => {
      const el = scrollRef.current;
      if (el) {
        el.scrollTop = el.scrollHeight;
      }
    });
  }, []);

  const engageFollow = useCallback(() => {
    setFollowLive(true);
    setUnseenCount(0);
    snapToBottom();
  }, [snapToBottom]);

  useEffect(() => {
    setComposerFeedback(null);
  }, [session.id]);

  useEffect(() => {
    const path = session.transcriptPath;
    if (!path) {
      setEvents([]);
      setLoading(false);
      setConnected(false);
      return;
    }

    let cancelled = false;
    let es: EventSource | null = null;
    let retryTimer: number | null = null;
    cursorLineRef.current = 0;
    cursorRef.current = null;
    setLoading(true);
    setError(null);
    setUnseenCount(0);

    const ac = new AbortController();
    fetchLiveSessionTail(path, { limit: compact ? 60 : 140, cameraSafe }, ac.signal)
      .then((res) => {
        if (cancelled) return;
        setEvents(res.events || []);
        cursorLineRef.current = res.nextLine || 0;
        cursorRef.current = (res as { cursor?: string }).cursor || null;
        setLoading(false);
        if (followRef.current) snapToBottom();
        connect(cursorLineRef.current, cursorRef.current);
      })
      .catch((e) => {
        if (!cancelled && (e as Error).name !== "AbortError") {
          setError(String(e));
          setLoading(false);
        }
      });

    const connect = (sinceLine: number, sinceCursor: string | null) => {
      if (cancelled) return;
      es = new EventSource(liveSessionStreamUrl(path, sinceLine, cameraSafe, sinceCursor));
      es.onopen = () => {
        if (!cancelled) setConnected(true);
      };
      es.addEventListener("reset", (rawEv) => {
        if (cancelled) return;
        try {
          const snap = JSON.parse((rawEv as MessageEvent).data) as {
            events?: LiveSessionEvent[];
            nextLine?: number;
            cursor?: string;
          };
          setEvents(snap.events || []);
          cursorLineRef.current = snap.nextLine || 0;
          cursorRef.current = snap.cursor || null;
          setUnseenCount(0);
          if (followRef.current) snapToBottom();
        } catch {
          // Ignore malformed reset snapshot
        }
      });
      es.addEventListener("live_event", (rawEv) => {
        if (cancelled) return;
        try {
          const data = JSON.parse((rawEv as MessageEvent).data) as {
            event?: LiveSessionEvent;
            nextLine?: number;
            cursor?: string;
          };
          if (typeof data.nextLine === "number" && data.nextLine > cursorLineRef.current) {
            cursorLineRef.current = data.nextLine;
          }
          if (typeof data.cursor === "string" && data.cursor) {
            cursorRef.current = data.cursor;
          }
          const ev = data.event;
          if (!ev) return;
          setEvents((prev) => {
            if (prev.some((p) => p.eventId === ev.eventId)) return prev;
            const next = [...prev, ev];
            return next.length > 400 ? next.slice(-400) : next;
          });
          if (followRef.current) {
            snapToBottom();
          } else {
            setUnseenCount((n) => n + 1);
          }
        } catch {
          // Ignore malformed chunk
        }
      });
      es.onerror = () => {
        if (cancelled) return;
        setConnected(false);
        es?.close();
        es = null;
        retryTimer = window.setTimeout(() => connect(cursorLineRef.current, cursorRef.current), 2500);
      };
    };

    return () => {
      cancelled = true;
      ac.abort();
      setConnected(false);
      if (retryTimer !== null) window.clearTimeout(retryTimer);
      es?.close();
    };
  }, [session.transcriptPath, compact, cameraSafe, snapToBottom]);

  const visibleEvents = useMemo(
    () =>
      events.filter((ev) => {
        const unit = classifyLiveUnit(ev);
        if (unit === "thinking") return showThinking;
        if (unit === "tool-call" || unit === "tool-result") return showTools;
        if (unit === "system" || unit === "meta") return showSystemMeta;
        return showMessages;
      }),
    [events, showThinking, showTools, showMessages, showSystemMeta]
  );

  useEffect(() => {
    if (followLive) snapToBottom();
  }, [visibleEvents.length, followLive, snapToBottom]);

  const fam = PROVIDER_FAMILIES[session.provider];
  const canSendLive =
    Boolean(session.terminal) &&
    (session.terminal?.adapter === "herdr" || session.terminal?.adapter === "wezterm");

  const handleSendPrompt = async () => {
    const clean = draft.trim();
    if (!clean || !session.terminal || sending) return;
    setSending(true);
    setComposerFeedback(null);
    try {
      const res = await sendLiveSessionPrompt({
        adapter: session.terminal.adapter,
        paneId: session.terminal.paneId,
        text: clean,
      });
      if (res.ok) {
        setDraft("");
        engageFollow();
        setComposerFeedback({
          ok: true,
          msg: `Sent to ${session.terminal.adapterName} (${session.terminal.paneId})`,
        });
        onRefreshRoster?.();
        window.setTimeout(() => {
          setComposerFeedback((cur) => (cur?.ok ? null : cur));
        }, 3500);
      } else {
        setComposerFeedback({ ok: false, msg: res.error || "Send failed" });
      }
    } catch (e) {
      setComposerFeedback({ ok: false, msg: String(e) });
    } finally {
      setSending(false);
      inputRef.current?.focus();
    }
  };

  const handleInterrupt = async () => {
    if (!session.terminal || session.terminal.adapter !== "herdr" || interrupting) return;
    setInterrupting(true);
    setComposerFeedback(null);
    try {
      const res = await interruptLiveSession({
        adapter: session.terminal.adapter,
        paneId: session.terminal.paneId,
      });
      setComposerFeedback({
        ok: Boolean(res.ok),
        msg: res.ok ? `Sent Ctrl-C to ${session.terminal.paneId}` : res.error || "Interrupt failed",
      });
    } catch (e) {
      setComposerFeedback({ ok: false, msg: String(e) });
    } finally {
      setInterrupting(false);
    }
  };

  const handleFocusExternal = async () => {
    if (!session.terminal) return;
    try {
      const res = await popoutTerminalPane(session.terminal.adapter, session.terminal.paneId);
      if (res.ok) {
        setComposerFeedback({
          ok: true,
          msg: `Focused ${session.terminal.adapterName} pane ${session.terminal.paneId}`,
        });
      } else {
        setComposerFeedback({ ok: false, msg: res.error || "Focus unavailable" });
      }
    } catch (e) {
      setComposerFeedback({ ok: false, msg: String(e) });
    }
  };

  return (
    <section className={`lv-stream ${compact ? "is-compact" : ""}`} aria-label={`Live stream for ${session.label}`}>
      <header className={`lv-stream-head card-${session.provider}`}>
        <div className="lv-stream-ident">
          {fam.mascotSrc && (
            <img className="lv-head-mascot" src={fam.mascotSrc} alt="" width={26} height={26} draggable={false} />
          )}
          <div className="lv-stream-titles">
            <strong className="lv-stream-name">{session.label}</strong>
            <span className="lv-stream-meta mono">
              {fam.name}
              {session.model ? ` · ${shortModelTag(session.model)}` : ""}
              {session.terminal ? ` · ${session.terminal.adapterName} ${session.terminal.paneId}` : ""}
              {session.cwd ? ` · ${session.cwd.split("/").pop() || session.cwd}` : ""}
            </span>
          </div>
        </div>

        <div className="lv-stream-actions">
          {!compact && (
            <div className="lv-layer-toggles" role="group" aria-label="Stream layers">
              <button
                type="button"
                className={`lv-mini ${showMessages ? "is-on" : ""}`}
                aria-pressed={showMessages}
                title="Show prompts and replies"
                onClick={() => setShowMessages((v) => !v)}
              >
                <span className="lv-unit-dot is-prompt" />
                <MessageSquareText size={13} />
              </button>
              <button
                type="button"
                className={`lv-mini ${showThinking ? "is-on" : ""}`}
                aria-pressed={showThinking}
                title="Show model reasoning (INV-02 default on)"
                onClick={() => setShowThinking((v) => !v)}
              >
                <span className="lv-unit-dot is-thinking" />
                <Cpu size={13} />
              </button>
              <button
                type="button"
                className={`lv-mini ${showTools ? "is-on" : ""}`}
                aria-pressed={showTools}
                title="Show tool calls and results"
                onClick={() => setShowTools((v) => !v)}
              >
                <span className="lv-unit-dot is-tool-call" />
                <Wrench size={13} />
              </button>
              <button
                type="button"
                className={`lv-mini ${showSystemMeta ? "is-on" : ""}`}
                aria-pressed={showSystemMeta}
                title="Show system and meta records"
                onClick={() => setShowSystemMeta((v) => !v)}
              >
                <span className="lv-unit-dot is-system" />
                <ShieldAlert size={13} />
              </button>
            </div>
          )}

          {session.transcriptPath && (
            <button
              type="button"
              className={`lv-follow-btn ${followLive ? "is-locked" : ""}`}
              aria-pressed={followLive}
              onClick={() => {
                if (followLive) {
                  setFollowLive(false);
                } else {
                  engageFollow();
                }
              }}
              title={
                followLive
                  ? "Following newest events automatically. Click to pause auto-scroll."
                  : "Auto-scroll paused. Click to jump to the live edge and lock follow."
              }
            >
              <span className={`tf-dot ${connected ? (followLive ? "is-jade" : "is-brass") : "is-ink"}`} />
              <span>{followLive ? "Live · Locked" : unseenCount > 0 ? `Jump to Live (+${unseenCount})` : "Follow Live"}</span>
              {!followLive && <ArrowDown size={12} />}
            </button>
          )}

          {session.terminal && (
            <button
              type="button"
              className="lv-mini"
              title={`Focus ${session.terminal.adapterName} pane ${session.terminal.paneId} externally`}
              onClick={() => void handleFocusExternal()}
            >
              <Terminal size={12.5} />
            </button>
          )}

          {session.teamupRootId && (
            <button
              type="button"
              className="lv-mini"
              title="Open coordinated Teamup run"
              onClick={() => onOpenTeamup(session.teamupRootId!)}
            >
              Run ↗
            </button>
          )}

          {session.transcriptPath && session.product !== "herdr" && session.product !== "wezterm" && (
            <button
              type="button"
              className="lv-mini"
              title="Open full session in History thread viewer"
              onClick={() => onOpenSession(session.product, session.sessionId)}
            >
              <ExternalLink size={12.5} />
            </button>
          )}

          {onUnpin && (
            <button type="button" className="lv-mini" title="Remove from grid" onClick={onUnpin}>
              ×
            </button>
          )}
        </div>
      </header>

      <div
        ref={scrollRef}
        className="lv-events"
        onScroll={(e) => {
          if (Date.now() < programmaticUntilRef.current) return;
          const el = e.currentTarget;
          const nearBottom = el.scrollHeight - el.scrollTop - el.clientHeight < 48;
          if (!nearBottom && followLive) {
            setFollowLive(false);
          } else if (nearBottom && !followLive) {
            setFollowLive(true);
            setUnseenCount(0);
          }
        }}
      >
        {loading ? (
          <div className="lv-empty">Tailing live transcript...</div>
        ) : error ? (
          <div className="lv-empty is-err">{error}</div>
        ) : !session.transcriptPath && session.terminal ? (
          <div className="lv-empty lv-ready-empty">
            <strong>
              {fam.name} is live in {session.terminal.adapterName} ({session.terminal.paneId})
            </strong>
            <p>
              Status: {session.terminal.agentState || "idle"}. Send a message below to drive this session directly —
              prompts, reasoning, tool calls, tool results, and replies stream here as soon as the agent writes its
              transcript.
            </p>
          </div>
        ) : visibleEvents.length === 0 ? (
          <div className="lv-empty">No events decoded in this stream yet.</div>
        ) : (
          visibleEvents.map((ev) => {
            const unit = classifyLiveUnit(ev);
            return (
              <article key={ev.eventId} className={`lv-ev is-unit-${unit}`}>
                <div className="lv-ev-head mono">
                  <span className="lv-ev-badge">{kindTag(ev, unit)}</span>
                  <span className="lv-ev-ts">{compactTimeSec(ev.tsUtc) || `L${ev.lineNo}`}</span>
                  {ev.model && <span className="lv-ev-model">{shortModelTag(ev.model)}</span>}
                  <span className="lv-ev-line">L{ev.lineNo}</span>
                </div>
                {ev.text && <pre className="lv-ev-body">{ev.text}</pre>}
                {ev.opaqueFields.length > 0 && (
                  <div className="lv-ev-opaque mono">
                    {ev.opaqueFields.map((of, i) => (
                      <span key={i}>
                        {of.field} · {fmtNum(of.bytes)} B · sha256:{of.sha256}
                      </span>
                    ))}
                  </div>
                )}
              </article>
            );
          })
        )}
      </div>

      {!compact && (
        <div className="lv-composer" aria-label="Live interactive chat composer">
          {canSendLive && session.terminal ? (
            <>
              <div className="lv-composer-meta mono">
                <span className="lv-composer-target">
                  <span
                    className={`tf-dot ${
                      session.terminal.agentState === "working" || session.terminal.agentState === "busy"
                        ? "is-jade"
                        : session.terminal.agentState === "blocked"
                        ? "is-crimson"
                        : "is-brass"
                    }`}
                  />
                  <span>
                    {session.terminal.adapterName} · {session.terminal.paneId}
                    {session.terminal.agentState ? ` · ${session.terminal.agentState}` : ""}
                  </span>
                </span>

                {composerFeedback && (
                  <span className={`lv-composer-status ${composerFeedback.ok ? "is-ok" : "is-err"}`}>
                    {composerFeedback.msg}
                  </span>
                )}

                {session.terminal.adapter === "herdr" && (
                  <button
                    type="button"
                    className="lv-interrupt-btn"
                    disabled={interrupting}
                    onClick={() => void handleInterrupt()}
                    title="Send Ctrl-C to interrupt this live Herdr agent"
                  >
                    <Square size={10} fill="currentColor" />
                    <span>Interrupt</span>
                  </button>
                )}
              </div>

              <div className="lv-composer-row">
                <textarea
                  ref={inputRef}
                  className="lv-composer-input"
                  rows={1}
                  value={draft}
                  onChange={(e) => setDraft(e.target.value)}
                  onKeyDown={(e) => {
                    if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing) {
                      e.preventDefault();
                      void handleSendPrompt();
                    }
                  }}
                  placeholder={`Message ${fam.name} directly in ${session.terminal.adapterName} (${session.terminal.paneId})…`}
                  aria-label={`Message ${fam.name} in ${session.terminal.adapterName}`}
                  disabled={sending}
                />
                <button
                  type="button"
                  className="lv-composer-send"
                  disabled={!draft.trim() || sending}
                  onClick={() => void handleSendPrompt()}
                  aria-label="Send message to live agent"
                  title="Send message (Enter)"
                >
                  <ArrowUp size={16} strokeWidth={2.1} />
                </button>
              </div>
            </>
          ) : (
            <div className="lv-composer-detached">
              <span className="mono">
                Detached transcript (no active Herdr pane bound).
              </span>
              <div className="lv-composer-detached-actions">
                {session.transcriptPath && (
                  <button
                    type="button"
                    className="tf-btn"
                    onClick={() => onOpenSession(session.product, session.sessionId)}
                  >
                    <ExternalLink size={13} /> Open in History
                  </button>
                )}
                {onNewChat && (
                  <button type="button" className="tf-btn is-primary" onClick={onNewChat}>
                    <MessageSquarePlus size={13} /> New Chat
                  </button>
                )}
              </div>
            </div>
          )}
        </div>
      )}
    </section>
  );
};

export const LiveSessionsView: React.FC<Props> = ({
  initialPaneId,
  onInitialPaneConsumed,
  onOpenSession,
  onOpenTeamup,
  onNewChat,
  onQueryMs,
  onLiveCountChange,
}) => {
  const [data, setData] = useState<LiveSessionsResponse | null>(null);
  const [digest, setDigest] = useState<WatcherReturnDigestResponse | null>(null);
  const [digestDismissed, setDigestDismissed] = useState(false);
  const [telemetryOpen, setTelemetryOpen] = useState(false);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [windowMin, setWindowMin] = useState<number>(240);
  const [filterFamily, setFilterFamily] = useState<"all" | "active" | "interactive" | ProviderFamilyId>("all");
  const [layoutMode, setLayoutMode] = useState<"focus" | "grid">("focus");
  const [cameraSafe, setCameraSafe] = useState(false);
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [pinnedIds, setPinnedIds] = useState<string[]>([]);

  const load = useCallback(
    async (refresh = false, signal?: AbortSignal) => {
      try {
        const [res, dig] = await Promise.all([
          fetchLiveSessions({ windowMinutes: windowMin, cameraSafe, refresh }, signal),
          fetchWatcherReturnDigest({ windowMinutes: windowMin, cameraSafe }, signal).catch(() => null),
        ]);
        setData(res);
        if (dig) setDigest(dig);
        setError(null);
        onQueryMs?.(res.queryMs);
        onLiveCountChange?.(res.liveCount);
        setSelectedId((cur) => {
          if (initialPaneId) {
            const byPane = res.sessions.find((s) => s.terminal?.paneId === initialPaneId);
            if (byPane) {
              onInitialPaneConsumed?.();
              return byPane.id;
            }
          }
          if (cur && res.sessions.some((s) => s.id === cur)) return cur;
          return res.sessions[0]?.id || null;
        });
        setPinnedIds((cur) => {
          const valid = cur.filter((id) => res.sessions.some((s) => s.id === id));
          if (valid.length > 0) return valid;
          return res.sessions.slice(0, 4).map((s) => s.id);
        });
      } catch (e) {
        if ((e as Error).name !== "AbortError") setError(String(e));
      } finally {
        if (!signal?.aborted) setLoading(false);
      }
    },
    [windowMin, cameraSafe, onQueryMs, onLiveCountChange, initialPaneId, onInitialPaneConsumed]
  );

  useEffect(() => {
    setLoading(true);
    const ac = new AbortController();
    void load(false, ac.signal);
    const timer = window.setInterval(() => {
      void load(false);
    }, 6000);
    return () => {
      ac.abort();
      window.clearInterval(timer);
    };
  }, [load]);

  const filteredSessions = useMemo(() => {
    const list = data?.sessions || [];
    if (filterFamily === "all") return list;
    if (filterFamily === "active") return list.filter((s) => s.state === "live");
    if (filterFamily === "interactive") return list.filter((s) => Boolean(s.terminal));
    return list.filter((s) => s.provider === filterFamily);
  }, [data, filterFamily]);

  const selectedSession = useMemo(
    () =>
      filteredSessions.find((s) => s.id === selectedId) ||
      data?.sessions.find((s) => s.id === selectedId) ||
      filteredSessions[0] ||
      null,
    [filteredSessions, data, selectedId]
  );

  const gridSessions = useMemo(() => {
    const all = data?.sessions || [];
    const pinned = pinnedIds
      .map((id) => all.find((s) => s.id === id))
      .filter((x): x is LiveSessionSummary => Boolean(x));
    return (pinned.length > 0 ? pinned : filteredSessions).slice(0, 4);
  }, [data, pinnedIds, filteredSessions]);

  const togglePin = (id: string) => {
    setPinnedIds((prev) => {
      if (prev.includes(id)) return prev.filter((x) => x !== id);
      return [...prev.slice(-3), id];
    });
  };

  return (
    <div className="lv-page">
      <header className="lv-bar">
        <div className="lv-bar-left">
          <div className="lv-title-row">
            <Radio size={15} strokeWidth={1.8} className={data && data.liveCount > 0 ? "lv-live-ic" : ""} />
            <h1 className="lv-title">Live sessions</h1>
            <span className="lv-stat mono">
              {data ? `${data.liveCount} active · ${data.total} discovered` : "Scanning..."}
            </span>
          </div>

          <div className="lv-filters" role="group" aria-label="Filter live sessions">
            {(
              [
                ["all", "All"],
                ["active", "Active now"],
                ["interactive", "Interactive"],
                ["claude", "Claude"],
                ["codex", "Codex"],
                ["gemini", "Gemini"],
                ["hermes", "Hermes"],
              ] as const
            ).map(([key, lbl]) => (
              <button
                key={key}
                type="button"
                className={`lv-chip ${filterFamily === key ? "is-on" : ""}`}
                aria-pressed={filterFamily === key}
                onClick={() => setFilterFamily(key)}
              >
                {lbl}
              </button>
            ))}
          </div>
        </div>

        <div className="lv-bar-right">
          <div className="tf-seg" role="group" aria-label="Discovery window">
            {WINDOWS.map(([mins, lbl]) => (
              <button
                key={mins}
                type="button"
                aria-pressed={windowMin === mins}
                onClick={() => setWindowMin(mins)}
              >
                {lbl}
              </button>
            ))}
          </div>

          <div className="tf-seg" role="group" aria-label="Watch layout">
            <button
              type="button"
              aria-pressed={layoutMode === "focus"}
              onClick={() => setLayoutMode("focus")}
              title="Single session interactive chat and structured live trace"
            >
              <Columns2 size={13} />
              <span>Focus</span>
            </button>
            <button
              type="button"
              aria-pressed={layoutMode === "grid"}
              onClick={() => setLayoutMode("grid")}
              title="Watch up to 4 independent sessions side-by-side simultaneously"
            >
              <LayoutGrid size={13} />
              <span>Multi-watch</span>
            </button>
          </div>

          <button
            type="button"
            className={`lv-chip ${telemetryOpen ? "is-on" : ""}`}
            aria-expanded={telemetryOpen}
            title="Show watcher input telemetry (Herdr panes, voice, shell failures, captured drafts)"
            onClick={() => setTelemetryOpen((v) => !v)}
          >
            <Activity size={12.5} />
            <span>
              Watcher
              {digest?.watcher?.counts
                ? ` · ${fmtNum(digest.watcher.counts.focusIntervals)}`
                : ""}
            </span>
            {telemetryOpen ? <ChevronUp size={12} /> : <ChevronDown size={12} />}
          </button>

          <Tip title={cameraSafe ? "Camera Safe on" : "Camera Safe off"} detail="Masks local file paths and trace bodies">
            <button
              type="button"
              className="tf-iconbtn"
              aria-pressed={cameraSafe}
              aria-label="Toggle Camera Safe"
              onClick={() => setCameraSafe((v) => !v)}
            >
              {cameraSafe ? <EyeOff size={14} /> : <Eye size={14} />}
            </button>
          </Tip>

          <button
            type="button"
            className="tf-iconbtn"
            aria-label="Refresh live sessions"
            title="Rescan active sessions and Herdr agents"
            onClick={() => void load(true)}
          >
            <RefreshCw size={14} className={loading ? "act-spin" : ""} />
          </button>
        </div>
      </header>

      {error && <div className="tf-note is-error">{error}</div>}

      {digest &&
        !digestDismissed &&
        (digest.readyTurns.length > 0 || (digest.repeatedFailures && digest.repeatedFailures.length > 0)) && (
          <section className="lv-digest" aria-label="Ready turns and repeated-failure witnesses">
            <div className="lv-digest-head">
              <span className="tf-dot is-brass" />
              <strong className="lv-digest-title">
                {digest.readyCount} {digest.readyCount === 1 ? "session waiting" : "sessions waiting"}
                {digest.continuingCount ? ` · ${digest.continuingCount} moving` : ""}
                {digest.repeatedFailures && digest.repeatedFailures.length > 0
                  ? ` · ${digest.repeatedFailures.length} repeated-tool loop${digest.repeatedFailures.length === 1 ? "" : "s"}`
                  : ""}
              </strong>
              <div className="lv-digest-pills">
                {digest.readyTurns.slice(0, 4).map((rt) => {
                  const ruleBadge =
                    rt.sortRule === "rule:captain-gate"
                      ? "needs input"
                      : rt.sortRule === "rule:repeated-failure"
                      ? `${rt.repetitions?.[0]?.count ?? 3}x repeat`
                      : rt.sortRule === "rule:blocking-decision"
                      ? "decision"
                      : fmtAge(rt.waitingSec);
                  return (
                    <button
                      key={rt.id}
                      type="button"
                      className={`lv-ready-btn card-${rt.provider} ${selectedSession?.id === rt.id ? "is-active" : ""}`}
                      onClick={() => {
                        setLayoutMode("focus");
                        setFilterFamily("all");
                        setSelectedId(rt.id);
                      }}
                      title={rt.sortReason || rt.lastPreview || rt.label}
                    >
                      <span className="lv-ready-name">{rt.label}</span>
                      <span className="lv-ready-wait mono">{ruleBadge}</span>
                    </button>
                  );
                })}
              </div>
              <button
                type="button"
                className="lv-mini lv-digest-close"
                aria-label="Dismiss waiting sessions strip"
                onClick={() => setDigestDismissed(true)}
              >
                <X size={12} />
              </button>
            </div>
          </section>
        )}

      {telemetryOpen && digest?.watcher && (
        <section className="lv-telemetry" aria-label="Watcher input telemetry">
          <div className="lv-tel-strip mono">
            <span className="lv-tel-kv">
              <span className={`tf-dot ${digest.watcher.available ? "is-jade" : "is-ink"}`} />
              <b>{digest.watcher.status}</b>
              {digest.watcher.lastHeartbeatUtc ? ` · ${compactTimeSec(digest.watcher.lastHeartbeatUtc)}` : ""}
            </span>
            <span className="lv-tel-kv">
              Focus <b>{fmtNum(digest.watcher.counts.focusIntervals)}</b>
            </span>
            <span className="lv-tel-kv">
              Voice <b>{fmtNum(digest.watcher.counts.voiceEvents)}</b>
              {digest.watcher.counts.voiceEmptyDrops > 0
                ? ` (${digest.watcher.counts.voiceEmptyDrops} empty)`
                : ""}
            </span>
            <span className="lv-tel-kv">
              Shell <b>{fmtNum(digest.watcher.counts.shellEvents)}</b>
              {digest.watcher.counts.shellFailures > 0
                ? ` (${digest.watcher.counts.shellFailures} non-zero)`
                : ""}
            </span>
            <span className="lv-tel-kv">
              Drafts <b>{fmtNum(digest.watcher.counts.transientDrafts)}</b>
            </span>
          </div>

          <div className="lv-tel-cols">
            <div className="lv-tel-col">
              <div className="lv-tel-label mono">Herdr-attributed terminal focus</div>
              {digest.watcher.attributedPanes.length === 0 ? (
                <div className="lv-tel-empty">
                  Awaiting new WezTerm / Herdr focus ticks since watcher restart.
                </div>
              ) : (
                <div className="lv-tel-list mono">
                  {digest.watcher.attributedPanes.slice(0, 5).map((p) => (
                    <div key={`${p.paneId}-${p.cwd}`} className="lv-tel-row">
                      <span className="lv-tel-agent">{p.agent || "pane"}</span>
                      <span className="lv-tel-path">{p.cwd || p.paneId}</span>
                      <span className="lv-tel-metric">{p.minutes.toFixed(1)}m</span>
                    </div>
                  ))}
                </div>
              )}
            </div>

            <div className="lv-tel-col">
              <div className="lv-tel-label mono">Recent non-zero shell exits</div>
              {digest.watcher.recentShellFailures.length === 0 ? (
                <div className="lv-tel-empty">No recent non-zero shell commands captured.</div>
              ) : (
                <div className="lv-tel-list mono">
                  {digest.watcher.recentShellFailures.slice(0, 5).map((sf, i) => (
                    <div key={`${sf.tsUtc}-${i}`} className="lv-tel-row">
                      <span className="lv-tel-exit">exit {sf.exitCode}</span>
                      <span className="lv-tel-cmd" title={sf.command}>
                        {sf.command || sf.cwd}
                      </span>
                      <span className="lv-tel-metric">{sf.branch || compactTimeSec(sf.tsUtc)}</span>
                    </div>
                  ))}
                </div>
              )}
            </div>
          </div>
        </section>
      )}

      {layoutMode === "grid" ? (
        <div className="lv-grid-wrap">
          {gridSessions.length === 0 ? (
            <div className="lv-empty">No active sessions in the last {windowMin} minutes.</div>
          ) : (
            <div className={`lv-multi-grid count-${gridSessions.length}`}>
              {gridSessions.map((sess) => (
                <LiveTranscriptStream
                  key={sess.id}
                  session={sess}
                  compact
                  cameraSafe={cameraSafe}
                  onOpenSession={onOpenSession}
                  onOpenTeamup={onOpenTeamup}
                  onNewChat={onNewChat}
                  onUnpin={pinnedIds.length > 1 ? () => togglePin(sess.id) : undefined}
                  onRefreshRoster={() => void load(true)}
                />
              ))}
            </div>
          )}
        </div>
      ) : (
        <div className="lv-split">
          <aside className="lv-roster" aria-label="Discovered sessions">
            {filteredSessions.length === 0 ? (
              <div className="lv-empty">No sessions match this filter.</div>
            ) : (
              filteredSessions.map((s) => {
                const active = selectedSession?.id === s.id;
                const pinned = pinnedIds.includes(s.id);
                const fam = PROVIDER_FAMILIES[s.provider];
                return (
                  <div
                    key={s.id}
                    role="button"
                    tabIndex={0}
                    className={`lv-row card-${s.provider} ${active ? "is-active" : ""}`}
                    onClick={() => setSelectedId(s.id)}
                    onKeyDown={(e) => {
                      if (e.key === "Enter" || e.key === " ") {
                        e.preventDefault();
                        setSelectedId(s.id);
                      }
                    }}
                  >
                    <div className="lv-row-main">
                      <div className="lv-row-top">
                        <span
                          className={`lv-state-dot ${
                            s.state === "live" ? "is-live" : s.state === "recent" ? "is-recent" : "is-idle"
                          }`}
                        />
                        <strong className="lv-row-title">{s.label}</strong>
                        <span className="lv-row-age mono">{fmtAge(s.ageSec)}</span>
                      </div>
                      <div className="lv-row-sub mono">
                        <span className="lv-row-provider">{fam.name}</span>
                        {s.model && <span>· {shortModelTag(s.model)}</span>}
                        {s.terminal && (
                          <span className="lv-badge">
                            <Terminal size={10} /> {s.terminal.adapterName}
                          </span>
                        )}
                        {s.teamupRootId && <span className="lv-badge">Teamup</span>}
                      </div>
                      {s.lastPreview && <div className="lv-row-prev">{s.lastPreview}</div>}
                    </div>
                    <button
                      type="button"
                      className={`lv-pin-btn ${pinned ? "is-pinned" : ""}`}
                      title={pinned ? "Pinned to Multi-watch grid" : "Pin to Multi-watch grid"}
                      aria-pressed={pinned}
                      onClick={(e) => {
                        e.stopPropagation();
                        togglePin(s.id);
                      }}
                    >
                      <Pin size={12} />
                    </button>
                  </div>
                );
              })
            )}
          </aside>

          <div className="lv-center">
            {selectedSession ? (
              <LiveTranscriptStream
                session={selectedSession}
                cameraSafe={cameraSafe}
                onOpenSession={onOpenSession}
                onOpenTeamup={onOpenTeamup}
                onNewChat={onNewChat}
                onRefreshRoster={() => void load(true)}
              />
            ) : (
              <div className="lv-empty">Select any active session to chat and watch its live structured trace.</div>
            )}
          </div>
        </div>
      )}
    </div>
  );
};
