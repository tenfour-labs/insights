import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { AnimatePresence, motion } from "motion/react";
import {
  Activity,
  Archive,
  ArrowDown,
  ArrowLeft,
  ArrowUpRight,
  Check,
  ChevronDown,
  ChevronRight,
  Clock,
  Copy,
  CornerDownRight,
  Cpu,
  Database,
  Eye,
  EyeOff,
  FileCode2,
  FileText,
  Folder,
  Info,
  Layers,
  Link2,
  Lock,
  MessageSquareText,
  Pin,
  RefreshCw,
  Search,
  Send,
  ShieldAlert,
  Sparkles,
  Square,
  Terminal,
  User,
  Wrench,
  X,
} from "lucide-react";
import {
  ackSinceLastVisit,
  actOnDecisionCard,
  fetchLiveRunStatus,
  fetchPassthroughStatus,
  fetchSinceLastVisit,
  fetchTeamupDetail,
  fetchTeamupEventDetail,
  fetchTeamupInterventions,
  fetchTeamups,
  liveTeamupStreamUrl,
  pinTraceAnchor,
  stopTeamupRun,
  submitTeamupSteer,
  togglePassthrough,
} from "../api";
import { getProductBrand } from "../brandAssets";
import type {
  DecisionCard,
  LiveRunStatusResponse,
  LiveStreamPayload,
  PassthroughStatus,
  SinceLastVisitResponse,
  TeamupBoardFinding,
  TeamupBoardMessage,
  TeamupDetailResponse,
  TeamupEvent,
  TeamupIntervention,
  TeamupLaunch,
  TeamupRootSummary,
  TeamupTraceAnchor,
  TeamupsListResponse,
} from "../types";
import { ProductMascot } from "./MotionIcons";
import { compactDate, compactTime, compactTimeSec, fmtNum } from "./Stamps";
import { Tip } from "./Tooltip";

interface Props {
  initialRootId?: string | null;
  showLabels?: boolean;
  onQueryMs?: (ms: number) => void;
  onCountChange?: (totalRoots: number) => void;
}

type TraceBucket = "thinking" | "tool" | "system" | "meta" | "user" | "agent";

function normalizeIncomingTraceEvent(
  payload: LiveStreamPayload,
  launches: TeamupLaunch[],
  fallbackSeq: number
): TeamupEvent | null {
  const raw = (payload.event || payload) as unknown as Record<string, unknown>;
  if (!raw || typeof raw !== "object") return null;
  const eventId = String(raw.eventId ?? raw.event_id ?? payload.eventId ?? `live-${fallbackSeq}`);
  const launchName = String(raw.launchName ?? raw.launch_name ?? payload.launchName ?? "");
  const rawLaunchId = String(raw.launchId ?? raw.launch_id ?? "");
  const matchedLaunch = launches.find(
    (l) => (rawLaunchId && l.launchId === rawLaunchId) || (launchName && l.launchName === launchName)
  );
  const isUnbound = !matchedLaunch && !rawLaunchId && !launchName;
  const rawOpaque = (raw.opaqueFields ?? raw.opaque_blobs) as unknown;
  const opaqueFields = Array.isArray(rawOpaque)
    ? rawOpaque.map((item) => {
        const rec = (item && typeof item === "object" ? item : {}) as Record<string, unknown>;
        const rawVal =
          typeof rec.rawValue === "string"
            ? rec.rawValue
            : typeof rec.raw_value === "string"
            ? rec.raw_value
            : typeof rec.value === "string"
            ? rec.value
            : "";
        return {
          field: String(rec.field ?? rec.key ?? "opaque_blob"),
          chars: Number(rec.chars ?? rec.length ?? rawVal.length),
          bytes: Number(rec.bytes ?? rec.byte_count ?? rec.length ?? rawVal.length),
          sha256: String(rec.sha256 ?? ""),
        };
      })
    : [];
  const textStr = String(raw.text ?? payload.text ?? "");
  const contentVal = raw.contentJson ?? raw.content_json ?? raw.rawJson ?? raw.payload ?? raw;
  const baseFlags =
    raw.sourceFlags && typeof raw.sourceFlags === "object"
      ? (raw.sourceFlags as Record<string, unknown>)
      : raw.source_flags && typeof raw.source_flags === "object"
      ? (raw.source_flags as Record<string, unknown>)
      : { source: String(raw.source ?? "live") };
  return {
    eventId,
    launchId: rawLaunchId || matchedLaunch?.launchId || (isUnbound ? "unbound" : launchName),
    launchName: launchName || matchedLaunch?.launchName || "unbound",
    attemptId: String(raw.attemptId ?? raw.attempt_id ?? (matchedLaunch ? "" : "unbound")),
    attemptIndex: Number(raw.attemptIndex ?? raw.attempt_index ?? 1),
    provider: String(raw.provider ?? payload.provider ?? matchedLaunch?.provider ?? "unknown"),
    providerSessionId:
      typeof raw.providerSessionId === "string"
        ? raw.providerSessionId
        : typeof raw.provider_session_id === "string"
        ? raw.provider_session_id
        : matchedLaunch?.providerSessionId ?? null,
    model: String(raw.model ?? matchedLaunch?.model ?? ""),
    seq: Number(raw.seq ?? raw.cursorSeq ?? raw.cursor_seq ?? fallbackSeq),
    lineNo: Number(raw.lineNo ?? raw.line_no ?? 0),
    blockIndex: Number(raw.blockIndex ?? raw.block_index ?? 0),
    tsUtc: String(raw.tsUtc ?? raw.ts_utc ?? payload.tsUtc ?? new Date().toISOString()),
    nativeId: String(raw.nativeId ?? raw.native_id ?? eventId),
    role: String(raw.role ?? "agent"),
    kind: String(raw.kind ?? payload.kind ?? "meta"),
    text: textStr,
    textTruncated: Boolean(raw.textTruncated ?? raw.truncated),
    textChars: Number(raw.textChars ?? textStr.length),
    contentJson: contentVal,
    contentTruncated: Boolean(raw.contentTruncated),
    contentBytes: Number(raw.contentBytes ?? 0),
    opaqueFields,
    locator: String(raw.locator ?? (raw.line_no ? `L${raw.line_no}` : `seq-${fallbackSeq}`)),
    sourceFlags: isUnbound ? { ...baseFlags, unbound: true } : baseFlags,
  };
}

function classifyTeamupEvent(ev: TeamupEvent): TraceBucket {
  const kind = (ev.kind || "").toLowerCase();
  const role = (ev.role || "").toLowerCase();
  if (kind === "thinking" || kind === "reasoning" || ev.opaqueFields.length > 0) return "thinking";
  if (kind === "tool_call" || kind === "tool_result" || role === "tool") return "tool";
  if (
    role === "system" ||
    role === "developer" ||
    kind === "system_prompt" ||
    kind === "context_injection" ||
    kind === "compaction_summary"
  ) {
    return "system";
  }
  if (role === "meta" || kind === "meta" || kind === "usage" || kind === "session_meta") return "meta";
  if (role === "user" || kind === "prompt" || kind === "user_message") return "user";
  return "agent";
}

function fmtUsd(val: number | null | undefined, exact = false): string {
  if (val == null || Number.isNaN(val)) return "n/a";
  if (val === 0) return "$0.00";
  if (exact) return `$${val.toFixed(val < 0.01 ? 6 : 5)}`;
  return `$${val.toFixed(val < 1 ? 4 : 2)}`;
}

function fmtBytes(bytes: number | null | undefined): string {
  if (bytes == null || bytes <= 0) return "0 B";
  if (bytes >= 1e9) return `${(bytes / 1e9).toFixed(2)} GB`;
  if (bytes >= 1e6) return `${(bytes / 1e6).toFixed(2)} MB`;
  if (bytes >= 1e3) return `${(bytes / 1e3).toFixed(1)} KB`;
  return `${bytes} B`;
}

function maskDisplay(value: string | null | undefined, cameraSafe: boolean, tag = "masked"): string {
  if (!value) return "";
  if (!cameraSafe) return value;
  if (value.includes("/")) {
    const parts = value.split("/").filter(Boolean);
    const tail = parts.length > 0 ? parts[parts.length - 1] : tag;
    return `~/${tag}/${tail}`;
  }
  if (value.length > 14) return `${value.slice(0, 6)}...${value.slice(-4)}`;
  return `[${tag}]`;
}

function stateTone(state: string | null | undefined): "jade" | "brass" | "red" | "muted" {
  const s = (state || "").toLowerCase();
  if (
    s === "done" ||
    s === "completed" ||
    s === "verified" ||
    s === "ok" ||
    s === "passed" ||
    s === "resolved"
  ) {
    return "jade";
  }
  if (s === "timeout" || s === "open" || s === "pending" || s === "running" || s === "partial") return "brass";
  if (s === "error" || s === "failed" || s === "crashed" || s === "rejected") return "red";
  return "muted";
}

function stateLabel(state: string | null | undefined): string {
  const s = (state || "").toLowerCase();
  if (!s) return "Unknown";
  if (s === "done" || s === "completed") return "Completed";
  if (s === "timeout") return "Timeout";
  if (s === "verified") return "Verified";
  if (s === "open") return "Open";
  if (s === "rejected") return "Rejected";
  if (s === "error" || s === "failed") return "Failed";
  return s.charAt(0).toUpperCase() + s.slice(1);
}

function providerShortName(provider: string): string {
  const p = (provider || "").toLowerCase();
  if (p === "claude" || p === "anthropic") return "Claude";
  if (p === "codex" || p === "openai") return "Codex";
  if (p === "agy" || p === "antigravity") return "Gemini";
  if (p === "gemini" || p === "google") return "Gemini";
  if (p === "hermes") return "Hermes";
  return provider || "Agent";
}

function launchRoleSubtitle(launch: TeamupLaunch): string {
  const raw = launch.launchName || launch.launchId;
  const cleaned = raw
    .replace(/^\d{8}-\d{6}-\d+-/, "")
    .replace(/^(codex|claude|gemini|agy|hermes)-/i, "");
  const formatted = cleaned
    .replace(/[-_]+/g, " ")
    .replace(/([a-z0-9])([A-Z])/g, "$1 $2")
    .trim();
  if (!formatted) return launch.openMode ? "Open brief" : "Contract review";
  return formatted.charAt(0).toUpperCase() + formatted.slice(1);
}

function shortModelName(model: string | null | undefined, fallback: string): string {
  if (!model) return fallback;
  return model.replace(/^claude-/, "").replace(/^gpt-/, "GPT-");
}

function formatJsonText(val: unknown): string {
  if (typeof val === "string") return val;
  try {
    return JSON.stringify(val, null, 2);
  } catch {
    return String(val);
  }
}

const LazyJsonFold: React.FC<{
  label: string;
  contentBytes: number;
  contentJson: unknown;
  defaultOpen: boolean;
  cameraSafe: boolean;
}> = React.memo(({ label, contentBytes, contentJson, defaultOpen, cameraSafe }) => {
  const [isOpen, setIsOpen] = useState(defaultOpen);
  const formatted = useMemo(() => {
    if (!isOpen || cameraSafe) return "";
    return formatJsonText(contentJson);
  }, [isOpen, cameraSafe, contentJson]);

  return (
    <details
      className="sv-raw-fold"
      open={isOpen}
      onToggle={(e) => setIsOpen(e.currentTarget.open)}
    >
      <summary>
        <span>{label}</span>
        <span className="num">{fmtBytes(contentBytes)}</span>
      </summary>
      {isOpen && (
        <pre className="sv-raw-pre code-mono">
          {cameraSafe ? `[Camera Safe active: ${fmtBytes(contentBytes)}]` : formatted}
        </pre>
      )}
    </details>
  );
});

interface TraceStepCardProps {
  ev: TeamupEvent;
  isHighlighted: boolean;
  isSteerTarget: boolean;
  isPinned: boolean;
  isPinning: boolean;
  isTruncated: boolean;
  isLoadingFull: boolean;
  cameraSafe: boolean;
  showLabels: boolean;
  onSteer: (ev: TeamupEvent) => void;
  onPin: (ev: TeamupEvent) => void;
  onLoadFull: (ev: TeamupEvent) => void;
}

const TraceStepCard: React.FC<TraceStepCardProps> = React.memo(
  ({
    ev,
    isHighlighted,
    isSteerTarget,
    isPinned,
    isPinning,
    isTruncated,
    isLoadingFull,
    cameraSafe,
    showLabels,
    onSteer,
    onPin,
    onLoadFull,
  }) => {
    const bucket = classifyTeamupEvent(ev);
    const isOpaque = ev.opaqueFields.length > 0;
    const isUnbound = ev.launchId === "unbound" || Boolean(ev.sourceFlags?.unbound);

    const kindLabel = isOpaque
      ? "Raw opaque blob"
      : bucket === "thinking"
      ? "Model reasoning"
      : ev.kind === "tool_call"
      ? "Tool call"
      : ev.kind === "tool_result"
      ? "Tool result"
      : bucket === "agent"
      ? "Agent reply"
      : bucket === "user"
      ? "Prompt"
      : `${ev.role || "event"} / ${ev.kind || "raw"}`;

    const unitClass =
      bucket === "thinking"
        ? "is-unit-thinking"
        : ev.kind === "tool_call"
        ? "is-unit-tool-call"
        : ev.kind === "tool_result" || ev.role === "tool"
        ? "is-unit-tool-result"
        : bucket === "system"
        ? "is-unit-system"
        : bucket === "meta"
        ? "is-unit-meta"
        : bucket === "user"
        ? "is-unit-prompt"
        : "is-unit-reply";

    return (
      <article
        id={`sv-ev-${ev.eventId}`}
        className={`sv-step ${unitClass} ${isHighlighted ? "is-highlighted" : ""} ${
          bucket === "thinking" ? "is-thinking" : ""
        }`}
      >
        <div className="sv-step-stamp">
          <span className="sv-step-kind-badge">{kindLabel}</span>
          {ev.tsSource === "inferred_launch_start" ? (
            <Tip
              title="Untimed stdout event"
              detail={
                ev.tsUtc
                  ? `Raw stdout omitted per-line clock time (launch started ${compactTimeSec(ev.tsUtc)} UTC).`
                  : "Raw stdout omitted per-line clock time."
              }
            >
              <span className="num">#{ev.seq}</span>
            </Tip>
          ) : (
            <span className="num" title={ev.tsUtc ? `${ev.tsUtc} (${ev.tsSource || "event"})` : undefined}>
              {compactTimeSec(ev.tsUtc) || `#${ev.seq}`}
            </span>
          )}
          {ev.model && (
            <>
              <span>·</span>
              <span className="code-mono">{shortModelName(ev.model, ev.provider)}</span>
            </>
          )}
          <span className="sv-step-loc code-mono">L{ev.lineNo}</span>
          {isUnbound && <span className="sv-quiet-chip is-brass">unbound</span>}
          <Tip
            title={isUnbound ? "Unbound event cannot be steered" : "Steer from this step"}
            detail={
              isUnbound
                ? "Live event has no bound launch attribution yet"
                : "Attach this trace step as a quoted anchor in the Live Interjection Composer"
            }
          >
            <button
              type="button"
              className={`sv-pin-step-btn ${isSteerTarget ? "is-pinned" : ""}`}
              disabled={isUnbound}
              onClick={() => onSteer(ev)}
              aria-label="Steer from this trace step"
            >
              <CornerDownRight size={12} strokeWidth={1.85} />
              {showLabels && <span>Steer</span>}
            </button>
          </Tip>
          <Tip
            title={isPinned ? "Pinned on board.sqlite" : "Pin trace anchor to board"}
            detail="Writes a clickable trace anchor and quoted excerpt directly to local board.sqlite (INV-03)"
          >
            <button
              type="button"
              className={`sv-pin-step-btn ${isPinned ? "is-pinned" : ""}`}
              disabled={isPinning}
              onClick={() => onPin(ev)}
              aria-label="Pin trace anchor to board"
            >
              {isPinned ? <Check size={12} strokeWidth={2.2} /> : <Pin size={12} strokeWidth={1.75} />}
              {(showLabels || isPinned) && <span>{isPinned ? "Pinned" : "Pin"}</span>}
            </button>
          </Tip>
        </div>

        {ev.text && (
          <pre
            className={`sv-step-prose ${
              bucket === "tool" || bucket === "meta" ? "code-mono sv-step-code" : ""
            }`}
          >
            {cameraSafe ? `[Camera Safe active: ${fmtNum(ev.textChars)} chars]` : ev.text}
          </pre>
        )}

        {isOpaque && (
          <div className="sv-opaque-card">
            <div className="sv-opaque-top">
              <span className="sv-opaque-label">
                <Lock size={13} strokeWidth={1.8} />
                <span>Raw opaque blob · 100% stored</span>
              </span>
              <span className="num">{compactTime(ev.tsUtc)}</span>
            </div>
            {ev.opaqueFields.map((of, idx) => (
              <div key={`${of.field}-${idx}`} className="sv-opaque-meta code-mono">
                {of.field} · {fmtBytes(of.bytes)} verbatim · sha256:
                {of.sha256.slice(0, 12)} · {maskDisplay(ev.locator, cameraSafe, "loc")}
              </div>
            ))}
            <div className="sv-opaque-note">
              Server-held provider key · Stored intact verbatim, cannot decrypt locally
            </div>
            {ev.contentJson != null && (
              <LazyJsonFold
                label="Verbatim raw JSON"
                contentBytes={ev.contentBytes}
                contentJson={ev.contentJson}
                defaultOpen={true}
                cameraSafe={cameraSafe}
              />
            )}
          </div>
        )}

        {!isOpaque && ev.contentJson != null && (
          <LazyJsonFold
            label="Structured payload JSON"
            contentBytes={ev.contentBytes}
            contentJson={ev.contentJson}
            defaultOpen={!ev.text}
            cameraSafe={cameraSafe}
          />
        )}

        {isTruncated && (
          <div className="sv-truncate-row">
            <span className="num">
              Inline cap 250,000 chars ({fmtNum(ev.textChars)} total).
            </span>
            <button
              type="button"
              className="sv-text-link"
              disabled={isLoadingFull}
              onClick={() => onLoadFull(ev)}
            >
              {isLoadingFull ? "Loading..." : "Load full untruncated trace inline"}
            </button>
          </div>
        )}
      </article>
    );
  }
);

function firstMeaningfulSnippet(text: string | null | undefined): string {
  if (!text) return "";
  const lines = text
    .split("\n")
    .map((ln) => ln.replace(/^#+\s*/, "").replace(/\*\*/g, "").trim())
    .filter((ln) => ln.length > 0 && ln !== "---");
  return lines.slice(0, 3).join(" ");
}

const WAVE_BARS_ACTIVE = [5, 11, 7, 15, 9, 13, 6, 14, 10, 8, 5];
const WAVE_BARS_QUIET = [3, 4, 3, 5, 4, 4, 3, 5, 4, 3, 3];

const WaveBars: React.FC<{ active: boolean }> = ({ active }) => {
  const bars = active ? WAVE_BARS_ACTIVE : WAVE_BARS_QUIET;
  return (
    <svg className="sv-wave" viewBox="0 0 56 18" aria-hidden="true">
      {bars.map((h, i) => (
        <rect
          key={i}
          x={i * 5 + 1}
          y={(18 - h) / 2}
          width="2.5"
          height={h}
          rx="1.25"
          fill="currentColor"
          opacity={active ? (i % 2 === 0 ? 0.86 : 0.56) : 0.34}
        />
      ))}
    </svg>
  );
};

export const TeamupReplayView: React.FC<Props> = ({
  initialRootId,
  showLabels = false,
  onQueryMs,
  onCountChange,
}) => {
  const [listData, setListData] = useState<TeamupsListResponse | null>(null);
  const [listLoading, setListLoading] = useState(true);
  const [listError, setListError] = useState<string | null>(null);

  const [switcherOpen, setSwitcherOpen] = useState(false);
  const [rootSearch, setRootSearch] = useState("");
  const [sourceFilter, setSourceFilter] = useState<"all" | "live" | "rescued">("all");
  const switcherRef = useRef<HTMLDivElement | null>(null);

  const [selectedRootId, setSelectedRootId] = useState<string | null>(initialRootId || null);
  const [detail, setDetail] = useState<TeamupDetailResponse | null>(null);
  const [detailLoading, setDetailLoading] = useState(false);
  const [detailError, setDetailError] = useState<string | null>(null);
  const [loadingMoreEvents, setLoadingMoreEvents] = useState(false);

  // Subview: Supervision Room (mockup_02) vs Trace Drill-Down (mockup_03)
  const [subview, setSubview] = useState<"room" | "trace">("room");
  const [cameraSafe, setCameraSafe] = useState(false);
  const [feedMode, setFeedMode] = useState<"board" | "exchanges">("board");
  const [findingFilter, setFindingFilter] = useState<"all" | "open" | "verified">("all");
  const [inspectedProof, setInspectedProof] = useState<TeamupBoardFinding | null>(null);
  const [copiedProofId, setCopiedProofId] = useState<string | null>(null);
  const [selectedBillingIdx, setSelectedBillingIdx] = useState(0);

  // Trace Drill-Down controls (INV-02: EVERY trace bucket defaults to true)
  const [selectedLaunchId, setSelectedLaunchId] = useState<string | null>(null);
  const [highlightedEventId, setHighlightedEventId] = useState<string | null>(null);
  const [traceSearch, setTraceSearch] = useState("");
  const [traceMetaTab, setTraceMetaTab] = useState<"prompt" | "meta" | "reply">("prompt");
  const [dossierOpen, setDossierOpen] = useState(true);
  const [showThinking, setShowThinking] = useState(true);
  const [showTools, setShowTools] = useState(true);
  const [showModel, setShowModel] = useState(true);
  const [showUser, setShowUser] = useState(true);
  const [showSystem, setShowSystem] = useState(true);
  const [showMeta, setShowMeta] = useState(true);
  const [fullEvents, setFullEvents] = useState<Record<string, TeamupEvent>>({});
  const [loadingFullIds, setLoadingFullIds] = useState<Record<string, boolean>>({});

  // Phase 2 live supervision SSE, pass-through logger, and board trace-anchor pinning
  const [liveStatus, setLiveStatus] = useState<LiveRunStatusResponse | null>(null);
  const [passthrough, setPassthrough] = useState<PassthroughStatus | null>(null);
  const [sseConnected, setSseConnected] = useState(false);
  const [backlogCount, setBacklogCount] = useState(0);
  const [stoppingRun, setStoppingRun] = useState(false);
  const [pinningIds, setPinningIds] = useState<Record<string, boolean>>({});
  const [pinnedIds, setPinnedIds] = useState<Record<string, boolean>>({});
  const [pinFeedback, setPinFeedback] = useState<string | null>(null);
  const liveCursorRef = useRef(0);
  const traceStepsRef = useRef<HTMLDivElement | null>(null);
  const renderSentinelRef = useRef<HTMLDivElement | null>(null);
  const isScrolledUpRef = useRef(false);
  const programmaticScrollUntilRef = useRef(0);
  const [followLive, setFollowLive] = useState(false);
  const followLiveRef = useRef(false);
  followLiveRef.current = followLive;
  const [renderWindow, setRenderWindow] = useState(40);

  // Phase 3B Live Interjection Composer + Quiet Since Last Visit
  const [sinceLastVisit, setSinceLastVisit] = useState<SinceLastVisitResponse | null>(null);
  const [showSinceLastVisit, setShowSinceLastVisit] = useState(false);
  const [ackingSinceLastVisit, setAckingSinceLastVisit] = useState(false);
  const [cardActionBusy, setCardActionBusy] = useState<string | null>(null);
  const [cardActionNotice, setCardActionNotice] = useState<string | null>(null);
  const [interventions, setInterventions] = useState<TeamupIntervention[]>([]);
  const [steerAnchorEvent, setSteerAnchorEvent] = useState<TeamupEvent | null>(null);
  const [steerText, setSteerText] = useState("");
  const [steerMode, setSteerMode] = useState<"next_turn_queue" | "turn_steer" | "board_correction_only">("next_turn_queue");
  const [steerSubmitting, setSteerSubmitting] = useState(false);
  const [steerReceipt, setSteerReceipt] = useState<{
    ok: boolean;
    state: string;
    detail: string;
    steered: boolean;
  } | null>(null);

  const loadList = useCallback(
    async (refresh = false, signal?: AbortSignal) => {
      setListLoading(true);
      setListError(null);
      try {
        const res = await fetchTeamups(refresh ? { refresh: true } : undefined, signal);
        setListData(res);
        onQueryMs?.(res.queryMs);
        onCountChange?.(res.total);
        setSelectedRootId((cur) => {
          if (cur && res.items.some((i) => i.rootId === cur)) return cur;
          if (initialRootId && res.items.some((i) => i.rootId === initialRootId)) return initialRootId;
          return res.items[0]?.rootId || null;
        });
      } catch (e) {
        if ((e as Error).name !== "AbortError") setListError(String(e));
      } finally {
        if (!signal?.aborted) setListLoading(false);
      }
    },
    [initialRootId, onCountChange, onQueryMs]
  );

  useEffect(() => {
    const ac = new AbortController();
    void loadList(false, ac.signal);
    return () => ac.abort();
  }, [loadList]);

  useEffect(() => {
    if (initialRootId) {
      setSelectedRootId(initialRootId);
      setSubview("room");
    }
  }, [initialRootId]);

  const loadDetail = useCallback(
    async (rootId: string, refresh = false, signal?: AbortSignal) => {
      setDetailLoading(true);
      setDetailError(null);
      setSelectedLaunchId(null);
      setHighlightedEventId(null);
      setTraceSearch("");
      setFullEvents({});
      setFindingFilter("all");
      setSelectedBillingIdx(0);
      try {
        const res = await fetchTeamupDetail(rootId, { limit: 600, offset: 0, refresh }, signal);
        setDetail(res);
        setFeedMode(res.board.messages.length > 0 ? "board" : "exchanges");
        onQueryMs?.(res.queryMs);
      } catch (e) {
        if ((e as Error).name !== "AbortError") setDetailError(String(e));
      } finally {
        if (!signal?.aborted) setDetailLoading(false);
      }
    },
    [onQueryMs]
  );

  useEffect(() => {
    if (!selectedRootId) return;
    const ac = new AbortController();
    void loadDetail(selectedRootId, false, ac.signal);
    setSteerAnchorEvent(null);
    setSteerReceipt(null);
    void fetchSinceLastVisit(selectedRootId, ac.signal)
      .then((res) => {
        if (!ac.signal.aborted) setSinceLastVisit(res);
      })
      .catch(() => {
        if (!ac.signal.aborted) setSinceLastVisit(null);
      });
    void fetchTeamupInterventions(selectedRootId, undefined, ac.signal)
      .then((res) => {
        if (!ac.signal.aborted) setInterventions(res.items || []);
      })
      .catch(() => {
        if (!ac.signal.aborted) setInterventions([]);
      });
    return () => ac.abort();
  }, [selectedRootId, loadDetail]);

  const refreshDetailInPlace = useCallback(
    async (rootId: string) => {
      try {
        const res = await fetchTeamupDetail(rootId, { limit: 600, offset: 0, refresh: true });
        setDetail(res);
        onQueryMs?.(res.queryMs);
      } catch {
        // Keep current detail on background refresh errors
      }
    },
    [onQueryMs]
  );

  // Phase 2: Poll pass-through status + live status, and attach SSE stream with cursor resume
  useEffect(() => {
    if (!selectedRootId) return;
    let cancelled = false;
    let es: EventSource | null = null;
    let retryTimer: number | null = null;
    liveCursorRef.current = 0;
    setBacklogCount(0);
    setPinnedIds({});

    const ac = new AbortController();
    fetchPassthroughStatus(ac.signal)
      .then((pt) => {
        if (!cancelled) setPassthrough(pt);
      })
      .catch(() => undefined);

    fetchLiveRunStatus(selectedRootId, ac.signal)
      .then((st) => {
        if (cancelled) return;
        setLiveStatus(st);
        if (st.passthrough) setPassthrough(st.passthrough);
        if (typeof st.cursorSeq === "number" && st.cursorSeq > liveCursorRef.current) {
          liveCursorRef.current = st.cursorSeq;
        }
      })
      .catch(() => {
        if (!cancelled) setLiveStatus(null);
      });

    const ingestPayload = (kind: string, raw: string) => {
      if (cancelled) return;
      let payload: LiveStreamPayload;
      try {
        payload = JSON.parse(raw) as LiveStreamPayload;
      } catch {
        return;
      }
      const nextCursor = Number(payload.cursorSeq ?? payload.cursor_seq ?? payload.seq ?? 0);
      if (nextCursor > liveCursorRef.current) {
        liveCursorRef.current = nextCursor;
      }

      if (kind === "trace_event") {
        setDetail((prev) => {
          if (!prev) return prev;
          const incoming = normalizeIncomingTraceEvent(payload, prev.launches, nextCursor || prev.events.length + 1);
          if (!incoming) return prev;
          if (prev.events.some((e) => e.eventId === incoming.eventId)) return prev;
          return {
            ...prev,
            events: [...prev.events, incoming],
            totalEvents: prev.totalEvents + 1,
            summary: {
              ...prev.summary,
              decodedEventCount: prev.summary.decodedEventCount + 1,
              thinkingCount:
                prev.summary.thinkingCount + (incoming.kind === "thinking" ? 1 : 0),
              opaqueBlockCount:
                prev.summary.opaqueBlockCount + (incoming.opaqueFields.length > 0 ? 1 : 0),
            },
          };
        });
        if (!followLiveRef.current || isScrolledUpRef.current) {
          setBacklogCount((n) => n + 1);
        } else {
          setRenderWindow((cur) => Math.max(cur + 1, 500));
          window.requestAnimationFrame(() => {
            if (traceStepsRef.current && followLiveRef.current && !isScrolledUpRef.current) {
              traceStepsRef.current.scrollTop = traceStepsRef.current.scrollHeight;
            }
          });
        }
      } else if (kind === "board_message" || kind === "anchor_pinned") {
        void refreshDetailInPlace(selectedRootId);
      } else if (kind === "participant_status" && payload.status) {
        setLiveStatus((prev) =>
          prev
            ? {
                ...prev,
                status: String((payload as unknown as { runStatus?: string }).runStatus || payload.status),
                active:
                  String((payload as unknown as { runStatus?: string }).runStatus || payload.status) === "running",
              }
            : prev
        );
      }
    };

    const connect = () => {
      if (cancelled) return;
      const url = liveTeamupStreamUrl(selectedRootId, liveCursorRef.current);
      es = new EventSource(url);
      es.onopen = () => {
        if (!cancelled) setSseConnected(true);
      };
      for (const evtName of [
        "trace_event",
        "board_message",
        "anchor_pinned",
        "participant_status",
        "heartbeat",
      ]) {
        es.addEventListener(evtName, (ev) => {
          ingestPayload(evtName, (ev as MessageEvent).data);
        });
      }
      es.onerror = () => {
        if (cancelled) return;
        setSseConnected(false);
        es?.close();
        es = null;
        retryTimer = window.setTimeout(connect, 3500);
      };
    };

    connect();

    return () => {
      cancelled = true;
      ac.abort();
      setSseConnected(false);
      if (retryTimer !== null) window.clearTimeout(retryTimer);
      es?.close();
    };
  }, [selectedRootId, refreshDetailInPlace]);

  // Close popover & modal on Escape / outside click
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        if (inspectedProof) setInspectedProof(null);
        else if (switcherOpen) setSwitcherOpen(false);
      }
    };
    const onDown = (e: MouseEvent) => {
      if (switcherOpen && switcherRef.current && !switcherRef.current.contains(e.target as Node)) {
        setSwitcherOpen(false);
      }
    };
    window.addEventListener("keydown", onKey);
    window.addEventListener("mousedown", onDown);
    return () => {
      window.removeEventListener("keydown", onKey);
      window.removeEventListener("mousedown", onDown);
    };
  }, [inspectedProof, switcherOpen]);

  const filteredRoots = useMemo(() => {
    const items = listData?.items || [];
    const q = rootSearch.trim().toLowerCase();
    return items.filter((item) => {
      const src = item.source.toLowerCase();
      const isRescue = src === "rescue" || src === "rescued";
      if (sourceFilter === "live" && isRescue) return false;
      if (sourceFilter === "rescued" && !isRescue) return false;
      if (!q) return true;
      return (
        item.label.toLowerCase().includes(q) ||
        item.repoName.toLowerCase().includes(q) ||
        item.rootId.toLowerCase().includes(q) ||
        item.providers.some((p) => p.toLowerCase().includes(q)) ||
        item.models.some((m) => m.toLowerCase().includes(q))
      );
    });
  }, [listData, rootSearch, sourceFilter]);

  // Keep the top participant strip calm and scannable (max 5 cards for First Proof, or top 4 diverse launches for giant repos)
  const stripLaunches = useMemo(() => {
    if (!detail) return [];
    if (detail.launches.length <= 5) return detail.launches;
    const picked: TeamupLaunch[] = [];
    const seenProviders = new Set<string>();
    for (let i = detail.launches.length - 1; i >= 0 && picked.length < 4; i--) {
      const l = detail.launches[i];
      if (!seenProviders.has(l.provider)) {
        seenProviders.add(l.provider);
        picked.push(l);
      }
    }
    for (let i = detail.launches.length - 1; i >= 0 && picked.length < 4; i--) {
      const l = detail.launches[i];
      if (!picked.some((p) => p.launchId === l.launchId)) picked.push(l);
    }
    return picked;
  }, [detail]);

  const filteredFindings = useMemo(() => {
    const items = detail?.board.findings || [];
    if (findingFilter === "all") return items;
    return items.filter((f) => f.state.toLowerCase() === findingFilter);
  }, [detail, findingFilter]);

  const activeLaunch = useMemo(() => {
    if (!detail) return null;
    if (selectedLaunchId) {
      return detail.launches.find((l) => l.launchId === selectedLaunchId) || detail.launches[0] || null;
    }
    return detail.launches[0] || null;
  }, [detail, selectedLaunchId]);

  const bucketCounts = useMemo(() => {
    const counts = { thinking: 0, tool: 0, agent: 0, user: 0, system: 0, meta: 0, opaque: 0 };
    if (!detail) return counts;
    for (const ev of detail.events) {
      if (selectedLaunchId && ev.launchId !== selectedLaunchId) continue;
      const b = classifyTeamupEvent(ev);
      counts[b] += 1;
      if (ev.opaqueFields.length > 0) counts.opaque += 1;
    }
    return counts;
  }, [detail, selectedLaunchId]);

  const filteredEvents = useMemo(() => {
    if (!detail) return [];
    const ql = traceSearch.trim().toLowerCase();
    return detail.events.filter((ev) => {
      if (selectedLaunchId && ev.launchId !== selectedLaunchId) return false;
      const bucket = classifyTeamupEvent(ev);
      if (bucket === "thinking" && !showThinking) return false;
      if (bucket === "tool" && !showTools) return false;
      if (bucket === "agent" && !showModel) return false;
      if (bucket === "user" && !showUser) return false;
      if (bucket === "system" && !showSystem) return false;
      if (bucket === "meta" && !showMeta) return false;
      if (ql) {
        const hay = [
          ev.text,
          ev.kind,
          ev.role,
          ev.model,
          ev.provider,
          ev.launchName,
          ev.providerSessionId || "",
          ev.locator,
          ev.opaqueFields.map((f) => f.field).join(" "),
        ]
          .join("\n")
          .toLowerCase();
        if (!hay.includes(ql)) return false;
      }
      return true;
    });
  }, [
    detail,
    selectedLaunchId,
    traceSearch,
    showThinking,
    showTools,
    showModel,
    showUser,
    showSystem,
    showMeta,
  ]);

  const openParticipantTrace = useCallback(
    (
      launchId: string | null,
      metaTab: "prompt" | "meta" | "reply" = "prompt",
      _rightMode?: "terminal" | "brief"
    ) => {
      setSelectedLaunchId(launchId);
      setHighlightedEventId(null);
      setTraceMetaTab(metaTab);
      setSubview("trace");
    },
    []
  );

  const handlePinTraceAnchor = useCallback(
    async (ev: TeamupEvent) => {
      if (!detail || pinningIds[ev.eventId]) return;
      setPinningIds((prev) => ({ ...prev, [ev.eventId]: true }));
      setPinFeedback(null);
      const excerptSource =
        ev.text ||
        (ev.opaqueFields.length > 0
          ? `${ev.opaqueFields[0].field} (${fmtBytes(ev.opaqueFields[0].bytes)} verbatim)`
          : `${ev.kind || "trace"} at L${ev.lineNo}`);
      const quotedExcerpt = excerptSource.trim();

      try {
        const res = await pinTraceAnchor({
          rootId: detail.root.rootId,
          launchId: ev.launchId,
          provider: ev.provider,
          providerSessionId: ev.providerSessionId,
          eventSeq: ev.seq,
          rawLocator: ev.locator || `L${ev.lineNo}`,
          quotedExcerpt,
          postBoardMessage: true,
        });
        if (res.ok) {
          setPinnedIds((prev) => ({ ...prev, [ev.eventId]: true }));
          setPinFeedback("Trace anchor pinned to board.sqlite");
          const syntheticMsg: TeamupBoardMessage = {
            id: `pinned-${ev.eventId}-${Date.now()}`,
            tsUtc: new Date().toISOString(),
            sender: ev.provider || "agent",
            recipient: "board",
            thread: "trace-anchor",
            kind: "anchor",
            body: `Pinned model reasoning anchor from ${ev.launchName || ev.launchId} (seq #${ev.seq}).`,
            refs: ev.locator || `L${ev.lineNo}`,
            replyTo: null,
            status: "pinned",
            traceAnchors: [
              {
                type: "trace_anchor",
                session_id: ev.providerSessionId || undefined,
                event_id: ev.eventId,
                locator: ev.locator || `L${ev.lineNo}`,
                label: `board.sqlite · ${(ev.providerSessionId || ev.launchId).slice(0, 8)}#L${ev.lineNo}`,
                excerpt: quotedExcerpt,
              },
            ],
            quotedReasoningExcerpts: [quotedExcerpt],
          };
          setDetail((prev) =>
            prev
              ? {
                  ...prev,
                  board: {
                    ...prev.board,
                    exists: true,
                    stats: {
                      ...prev.board.stats,
                      messages: prev.board.stats.messages + 1,
                      traceAnchors: prev.board.stats.traceAnchors + 1,
                      quotedExcerpts: prev.board.stats.quotedExcerpts + 1,
                    },
                    messages: [...prev.board.messages, syntheticMsg],
                  },
                }
              : prev
          );
          window.setTimeout(() => setPinFeedback(null), 2600);
        } else {
          setPinFeedback(res.error || "Could not pin anchor");
        }
      } catch (e) {
        setPinFeedback(String(e));
      } finally {
        setPinningIds((prev) => ({ ...prev, [ev.eventId]: false }));
      }
    },
    [detail, pinningIds]
  );

  const handleStopLiveRun = useCallback(async () => {
    if (!detail || stoppingRun) return;
    setStoppingRun(true);
    try {
      await stopTeamupRun({ rootId: detail.root.rootId, runId: liveStatus?.runId || undefined });
      setLiveStatus((prev) => (prev ? { ...prev, active: false, status: "stopped" } : prev));
    } finally {
      setStoppingRun(false);
    }
  }, [detail, liveStatus?.runId, stoppingRun]);

  const handleTogglePassthroughPill = useCallback(async () => {
    try {
      const next = await togglePassthrough(!passthrough?.running);
      setPassthrough(next);
    } catch {
      // Ignore if passthrough endpoint offline
    }
  }, [passthrough?.running]);

  const handleAckSinceLastVisit = useCallback(async () => {
    if (!detail || ackingSinceLastVisit) return;
    setAckingSinceLastVisit(true);
    try {
      await ackSinceLastVisit(
        detail.root.rootId,
        sinceLastVisit?.cursor?.latestMessageId ?? undefined,
        sinceLastVisit?.cursor?.latestRevisionSeq ?? undefined
      );
      const updated = await fetchSinceLastVisit(detail.root.rootId);
      setSinceLastVisit(updated);
    } catch {
      // Archived read-only board cannot persist cursor; close drawer quietly.
      setShowSinceLastVisit(false);
    } finally {
      setAckingSinceLastVisit(false);
    }
  }, [
    ackingSinceLastVisit,
    detail,
    sinceLastVisit?.cursor?.latestMessageId,
    sinceLastVisit?.cursor?.latestRevisionSeq,
  ]);

  const jumpToDecisionTarget = useCallback(
    (target: DecisionCard["traceTarget"] | undefined) => {
      if (!detail || !target) return;
      const byId = target.launchId
        ? detail.launches.find((l) => l.launchId === target.launchId)
        : null;
      const byName =
        !byId && target.launchName
          ? detail.launches.find((l) => l.launchName === target.launchName)
          : null;
      const chosen = byId || byName || detail.launches[0] || null;
      if (chosen) {
        setSelectedLaunchId(chosen.launchId);
      }
      setSubview("trace");
      setShowSinceLastVisit(false);
    },
    [detail]
  );

  const handleDecisionCardAction = useCallback(
    async (card: DecisionCard, actionId: string) => {
      if (!detail || cardActionBusy) return;
      if (actionId === "open_trace") {
        // Jump 1-click into verbatim trace while logging host observation quietly
        jumpToDecisionTarget(card.traceTarget);
        if (detail.root.source !== "rescue") {
          void actOnDecisionCard({
            rootId: detail.root.rootId,
            cardId: card.cardId,
            lifecycleId: card.lifecycleId,
            offerId: card.offerId,
            actionId: "open_trace",
          }).catch(() => {});
        }
        return;
      }
      setCardActionBusy(`${card.cardId}:${actionId}`);
      setCardActionNotice(null);
      try {
        const res = await actOnDecisionCard({
          rootId: detail.root.rootId,
          cardId: card.cardId,
          lifecycleId: card.lifecycleId,
          offerId: card.offerId,
          actionId,
        });
        if (!res.ok) {
          setCardActionNotice(res.error || `Action blocked (${res.code || "stale"}).`);
          const refreshed = await fetchSinceLastVisit(detail.root.rootId).catch(() => null);
          if (refreshed) setSinceLastVisit(refreshed);
          return;
        }
        if (res.sinceLastVisit) {
          setSinceLastVisit(res.sinceLastVisit);
        } else {
          const refreshed = await fetchSinceLastVisit(detail.root.rootId).catch(() => null);
          if (refreshed) setSinceLastVisit(refreshed);
        }
        void refreshDetailInPlace(detail.root.rootId);
      } catch (err) {
        setCardActionNotice(err instanceof Error ? err.message : String(err));
      } finally {
        setCardActionBusy(null);
      }
    },
    [cardActionBusy, detail, jumpToDecisionTarget, refreshDetailInPlace]
  );

  const handleSubmitSteer = useCallback(async () => {
    if (!detail || steerSubmitting) return;
    const clean = steerText.trim();
    if (!clean) return;
    const targetEv = steerAnchorEvent;
    const targetLaunch =
      (targetEv
        ? detail.launches.find((l) => l.launchId === targetEv.launchId)
        : detail.launches.find((l) => l.launchId === selectedLaunchId)) ||
      detail.launches[0] ||
      null;
    const isUnbound = Boolean(
      targetEv && (targetEv.launchId === "unbound" || targetEv.sourceFlags?.unbound)
    );
    if (isUnbound) {
      setSteerReceipt({
        ok: false,
        state: "rejected",
        detail: "Blocked: cannot steer an unbound event.",
        steered: false,
      });
      return;
    }

    setSteerSubmitting(true);
    setSteerReceipt(null);
    try {
      const res = await submitTeamupSteer({
        rootId: detail.root.rootId,
        runId: liveStatus?.runId || detail.root.rootId,
        targetMode: steerMode,
        provider: targetEv?.provider || targetLaunch?.provider || "codex",
        launchId: targetEv?.launchId || targetLaunch?.launchId || undefined,
        providerSessionId:
          targetEv?.providerSessionId || targetLaunch?.providerSessionId || undefined,
        rawLocator: targetEv?.locator || undefined,
        quotedExcerpt: targetEv?.text?.trim() || undefined,
        eventSeq: targetEv?.seq,
        eventUnbound: isUnbound,
        correctionText: clean,
      });
      if (res.ok && res.intervention) {
        const iv = res.intervention;
        setInterventions((prev) => [iv, ...prev]);
        setSteerText("");
        setSteerAnchorEvent(null);
        setSteerReceipt({
          ok: true,
          state: iv.delivery_stage || iv.state,
          steered: iv.steered,
          detail: `${iv.state}${iv.transcript_entry_id ? ` · entry ${iv.transcript_entry_id}` : ""}${
            iv.anchor_id ? ` · anchor ${iv.anchor_id}` : ""
          }${
            iv.orchestrator_notice_msg_id ? ` · orchestrator notified (#${iv.orchestrator_notice_msg_id})` : ""
          }`,
        });
        void refreshDetailInPlace(detail.root.rootId);
        void fetchSinceLastVisit(detail.root.rootId)
          .then((slv) => setSinceLastVisit(slv))
          .catch(() => {});
      } else {
        setSteerReceipt({
          ok: false,
          state: res.intervention?.state || res.code || "rejected",
          steered: false,
          detail: res.error || "Steer was not accepted.",
        });
      }
    } catch (err) {
      setSteerReceipt({
        ok: false,
        state: "rejected",
        steered: false,
        detail: err instanceof Error ? err.message : String(err),
      });
    } finally {
      setSteerSubmitting(false);
    }
  }, [detail, liveStatus?.runId, refreshDetailInPlace, selectedLaunchId, steerAnchorEvent, steerMode, steerSubmitting, steerText]);

  const handleJumpTraceAnchor = useCallback(
    async (anchor: TeamupTraceAnchor) => {
      if (!detail) return;
      const matchedLaunch = anchor.launch_id
        ? detail.launches.find((l) => l.launchId === anchor.launch_id)
        : anchor.session_id
        ? detail.launches.find((l) => l.providerSessionId === anchor.session_id)
        : null;
      setSelectedLaunchId(matchedLaunch ? matchedLaunch.launchId : null);
      const matchedEvent = detail.events.find((ev) => {
        if (anchor.event_id && ev.eventId === anchor.event_id) return true;
        if (anchor.locator && ev.locator === anchor.locator) return true;
        if (anchor.session_id && ev.providerSessionId === anchor.session_id) {
          if (anchor.locator && ev.locator.includes(anchor.locator)) return true;
          return !anchor.locator;
        }
        return false;
      });
      let scrollTargetId: string | null = null;
      if (matchedEvent) {
        scrollTargetId = matchedEvent.eventId;
        setHighlightedEventId(matchedEvent.eventId);
      } else {
        // Server-side deterministic anchor lookup when target event is outside current page window
        try {
          const fetched = await fetchTeamupDetail(detail.root.rootId, {
            launchId: matchedLaunch ? matchedLaunch.launchId : undefined,
            focusEventId: anchor.event_id || undefined,
            anchorLocator: !anchor.event_id ? (anchor.locator || anchor.ref || undefined) : undefined,
            limit: detail.limit || 250,
          });
          setDetail(fetched);
          scrollTargetId =
            fetched.focusedEventId ||
            fetched.events.find(
              (ev) =>
                (anchor.event_id && ev.eventId === anchor.event_id) ||
                (anchor.locator && ev.locator.includes(anchor.locator))
            )?.eventId ||
            null;
          setHighlightedEventId(scrollTargetId);
        } catch {
          setHighlightedEventId(null);
          if (anchor.locator || anchor.ref) {
            setTraceSearch(anchor.locator || anchor.ref || "");
          }
        }
      }
      setSubview("trace");
      if (scrollTargetId) {
        const targetDomId = `sv-ev-${scrollTargetId}`;
        window.setTimeout(() => {
          document.getElementById(targetDomId)?.scrollIntoView({
            behavior: "smooth",
            block: "center",
          });
        }, 80);
      }
    },
    [detail]
  );

  const handleLoadFullEvent = useCallback(
    async (ev: TeamupEvent) => {
      if (!detail) return;
      setLoadingFullIds((prev) => ({ ...prev, [ev.eventId]: true }));
      try {
        const res = await fetchTeamupEventDetail(detail.root.rootId, ev.eventId);
        setFullEvents((prev) => ({ ...prev, [ev.eventId]: res.event }));
      } finally {
        setLoadingFullIds((prev) => ({ ...prev, [ev.eventId]: false }));
      }
    },
    [detail]
  );

  const renderedEvents = useMemo(
    () => (followLive ? filteredEvents : filteredEvents.slice(0, renderWindow)),
    [filteredEvents, renderWindow, followLive]
  );

  const snapTraceToBottom = useCallback(() => {
    programmaticScrollUntilRef.current = Date.now() + 400;
    const doSnap = () => {
      if (traceStepsRef.current) {
        traceStepsRef.current.scrollTop = traceStepsRef.current.scrollHeight;
      }
    };
    window.requestAnimationFrame(() => {
      doSnap();
      window.requestAnimationFrame(doSnap);
    });
  }, []);

  const jumpToLiveEdge = useCallback(() => {
    setFollowLive(true);
    setBacklogCount(0);
    isScrolledUpRef.current = false;
    setRenderWindow(Math.max(40, filteredEvents.length));
    snapTraceToBottom();
  }, [filteredEvents.length, snapTraceToBottom]);

  useEffect(() => {
    if (followLive) {
      setRenderWindow(Math.max(40, filteredEvents.length));
      snapTraceToBottom();
    } else {
      setRenderWindow(40);
    }
  }, [selectedRootId, selectedLaunchId, traceSearch, showThinking, showTools, showModel, showUser, showSystem, showMeta, subview, followLive, filteredEvents.length, snapTraceToBottom]);

  useEffect(() => {
    if (!highlightedEventId) return;
    const idx = filteredEvents.findIndex((ev) => ev.eventId === highlightedEventId);
    if (idx >= 0) {
      setRenderWindow((cur) => Math.max(cur, idx + 24));
    }
  }, [highlightedEventId, filteredEvents]);

  useEffect(() => {
    if (subview !== "trace") return;
    const rootEl = traceStepsRef.current;
    const sentinel = renderSentinelRef.current;
    if (!rootEl || !sentinel || renderWindow >= filteredEvents.length) return;
    const obs = new IntersectionObserver(
      (entries) => {
        if (entries.some((entry) => entry.isIntersecting)) {
          setRenderWindow((cur) => Math.min(filteredEvents.length, cur + 60));
        }
      },
      { root: rootEl, rootMargin: "320px" }
    );
    obs.observe(sentinel);
    return () => obs.disconnect();
  }, [subview, renderWindow, filteredEvents.length]);

  const handleSelectSteerEvent = useCallback((ev: TeamupEvent) => {
    setSteerAnchorEvent(ev);
  }, []);

  const handlePinTraceAnchorStable = useCallback(
    (ev: TeamupEvent) => {
      void handlePinTraceAnchor(ev);
    },
    [handlePinTraceAnchor]
  );

  const handleLoadFullEventStable = useCallback(
    (ev: TeamupEvent) => {
      void handleLoadFullEvent(ev);
    },
    [handleLoadFullEvent]
  );

  const handleLoadMoreEvents = useCallback(async () => {
    if (!detail || loadingMoreEvents) return;
    if (detail.events.length >= detail.totalEvents) return;
    setLoadingMoreEvents(true);
    try {
      const next = await fetchTeamupDetail(detail.root.rootId, {
        limit: 600,
        offset: detail.events.length,
      });
      setDetail((prev) =>
        prev
          ? {
              ...prev,
              events: [...prev.events, ...next.events],
              offset: next.offset,
              totalEvents: next.totalEvents,
            }
          : next
      );
      onQueryMs?.(next.queryMs);
    } finally {
      setLoadingMoreEvents(false);
    }
  }, [detail, loadingMoreEvents, onQueryMs]);

  const handleCopyProof = useCallback((finding: TeamupBoardFinding) => {
    if (!finding.proof) return;
    void navigator.clipboard?.writeText(finding.proof);
    setCopiedProofId(String(finding.id));
    window.setTimeout(() => setCopiedProofId(null), 1800);
  }, []);

  const activeBilling = useMemo(() => {
    if (!detail || detail.billingObservations.length === 0) return null;
    return detail.billingObservations[selectedBillingIdx] || detail.billingObservations[0];
  }, [detail, selectedBillingIdx]);

  const openFindingsCount = useMemo(() => {
    return (detail?.board.findings || []).filter((f) => f.state.toLowerCase() === "open").length;
  }, [detail]);

  const activeRootItem: TeamupRootSummary | null = useMemo(() => {
    if (!listData || !selectedRootId) return null;
    return listData.items.find((i) => i.rootId === selectedRootId) || null;
  }, [listData, selectedRootId]);

  return (
    <div className="sv-page">
      {/* Calm Header with Clickable Run Switcher Popover & Icon-Only Controls */}
      <header className="sv-header">
        <div className="sv-header-left" ref={switcherRef}>
          <Tip
            title="Switch Teamup Run"
            detail={`Browse all ${listData ? fmtNum(listData.total) : "44"} live and rescued Teamup roots`}
            meta={activeRootItem ? activeRootItem.repoName : undefined}
          >
            <button
              type="button"
              className="sv-title-trigger"
              onClick={() => setSwitcherOpen((v) => !v)}
              aria-expanded={switcherOpen}
              aria-haspopup="listbox"
            >
              <h1 className="sv-title">
                {detail?.root.label || activeRootItem?.label || "Active runs"}
              </h1>
              <ChevronDown
                size={18}
                strokeWidth={1.75}
                className={`sv-title-chevron ${switcherOpen ? "is-open" : ""}`}
              />
            </button>
          </Tip>

          {detail && (
            <Tip
              title="Run Summary"
              detail={`${detail.summary.completedCount} completed, ${detail.summary.timeoutCount} timeout, ${detail.summary.thinkingCount} model reasoning blocks, ${detail.summary.opaqueBlockCount} raw blobs`}
              meta={maskDisplay(detail.root.rootPath, cameraSafe, "teamup-root")}
            >
              <div className="sv-subtitle">
                <Folder size={13.5} strokeWidth={1.6} />
                <span>{detail.root.repoName}</span>
                <span className="sv-sep">·</span>
                <span className="num">
                  {fmtNum(detail.summary.launchCount)} launches ·{" "}
                  {fmtNum(detail.summary.providerSessionCount)} sessions ·{" "}
                  {fmtNum(detail.summary.decodedEventCount)} events
                </span>
                {detail.usageSummary.dedupedTotalCostUsd != null && (
                  <>
                    <span className="sv-sep">·</span>
                    <span className="num">{fmtUsd(detail.usageSummary.dedupedTotalCostUsd, true)}</span>
                  </>
                )}
              </div>
            </Tip>
          )}

          {/* Origin-Aware Floating Run Switcher Popover (Replaces permanent 260px sidebar) */}
          <AnimatePresence>
            {switcherOpen && (
              <motion.div
                className="sv-switcher-popover"
                role="listbox"
                aria-label="Teamup runs"
                initial={{ opacity: 0, transform: "scale(0.96) translateY(-4px)" }}
                animate={{ opacity: 1, transform: "scale(1) translateY(0px)" }}
                exit={{ opacity: 0, transform: "scale(0.96) translateY(-4px)" }}
                transition={{ duration: 0.16, ease: [0.23, 1, 0.32, 1] }}
              >
                <div className="sv-switcher-top">
                  <div className="sv-search-field">
                    <Search size={13.5} strokeWidth={1.7} className="sv-search-ic" />
                    <input
                      type="text"
                      className="sv-search-input"
                      value={rootSearch}
                      onChange={(e) => setRootSearch(e.target.value)}
                      placeholder={`Filter ${listData ? fmtNum(listData.total) : "44"} runs, repos, models...`}
                      autoFocus
                    />
                  </div>
                  <div className="sv-switcher-filters">
                    <Tip title="All Runs" detail="Show both live and rescued Teamup roots">
                      <button
                        type="button"
                        className={`sv-mini-ic-btn ${sourceFilter === "all" ? "is-active" : ""}`}
                        onClick={() => setSourceFilter("all")}
                        aria-label="All runs"
                      >
                        <Layers size={13.5} strokeWidth={1.7} />
                        {showLabels && <span>All</span>}
                      </button>
                    </Tip>
                    <Tip title="Live Repos" detail="Show First Proof and active repository Teamups">
                      <button
                        type="button"
                        className={`sv-mini-ic-btn ${sourceFilter === "live" ? "is-active" : ""}`}
                        onClick={() => setSourceFilter("live")}
                        aria-label="Live runs"
                      >
                        <Sparkles size={13.5} strokeWidth={1.7} />
                        {showLabels && <span>Live</span>}
                      </button>
                    </Tip>
                    <Tip title="Rescued Archive" detail="Show Phase 0 read-only rescued Teamups">
                      <button
                        type="button"
                        className={`sv-mini-ic-btn ${sourceFilter === "rescued" ? "is-active" : ""}`}
                        onClick={() => setSourceFilter("rescued")}
                        aria-label="Rescued runs"
                      >
                        <Archive size={13.5} strokeWidth={1.7} />
                        {showLabels && <span>Rescued</span>}
                      </button>
                    </Tip>
                  </div>
                </div>

                {listError && <div className="sv-error-inline">{listError}</div>}

                <div className="sv-switcher-list">
                  {listLoading && !listData && (
                    <div className="sv-empty-quiet">Indexing Teamup roots...</div>
                  )}
                  {filteredRoots.map((item) => {
                    const isSelected = item.rootId === selectedRootId;
                    return (
                      <button
                        key={item.rootId}
                        type="button"
                        role="option"
                        aria-selected={isSelected}
                        className={`sv-switcher-row ${isSelected ? "is-selected" : ""}`}
                        onClick={() => {
                          setSelectedRootId(item.rootId);
                          setSubview("room");
                          setSwitcherOpen(false);
                        }}
                      >
                        <div className="sv-switcher-row-main">
                          <div className="sv-switcher-row-title">
                            {item.isFirstProof && <span className="sv-red-dot" aria-hidden="true" />}
                            <span>{item.label}</span>
                          </div>
                          <div className="sv-switcher-row-sub">
                            <span className="code-mono">{item.repoName}</span>
                            <span className="num">
                              {item.launchCount}L · {item.providerSessionCount}S
                              {item.findingCount > 0 ? ` · ${item.findingCount}F` : ""}
                            </span>
                            {item.latestTsUtc && <span className="num">{compactDate(item.latestTsUtc)}</span>}
                          </div>
                        </div>
                        <div className="sv-switcher-row-right">
                          <div className="sv-avatar-mini-row">
                            {item.providers.slice(0, 3).map((p) => (
                              <ProductMascot key={p} product={p} size={18} />
                            ))}
                          </div>
                          {item.dedupedCostUsd != null && item.dedupedCostUsd > 0 && (
                            <span className="num sv-switcher-cost">{fmtUsd(item.dedupedCostUsd)}</span>
                          )}
                        </div>
                      </button>
                    );
                  })}
                  {!listLoading && filteredRoots.length === 0 && (
                    <div className="sv-empty-quiet">No matching Teamup runs.</div>
                  )}
                </div>
              </motion.div>
            )}
          </AnimatePresence>
        </div>

        {/* Right Utility Icons (Icon-First with Hover <Tip>) */}
        <div className="sv-head-actions">
          {subview === "trace" && (
            <Tip
              title={
                passthrough?.running
                  ? "127.0.0.1 Pass-Through Logger Active"
                  : "127.0.0.1 Pass-Through Logger Idle"
              }
              detail={
                passthrough?.running
                  ? `Listening at ${passthrough.baseUrl || "http://127.0.0.1"} with intact TLS (${fmtNum(passthrough.requestsCaptured)} reqs, ${fmtNum(passthrough.opaqueBlobsPreserved)} raw blobs). Click to toggle.`
                  : "Documented ANTHROPIC_BASE_URL / OPENAI_BASE_URL local logger. Click to start."
              }
            >
              <button
                type="button"
                className={`sv-quiet-chip ${passthrough?.running ? "is-jade" : ""}`}
                onClick={() => void handleTogglePassthroughPill()}
              >
                <span className={`sv-inline-dot ${passthrough?.running ? "is-jade" : "is-muted"}`} />
                <span className="num">127.0.0.1 Pass-Through</span>
              </button>
            </Tip>
          )}

          {liveStatus?.active && (
            <Tip title="Stop Managed Live Run" detail="Send SIGTERM to managed Teamup worker processes">
              <button
                type="button"
                className="sv-icon-pill is-active"
                disabled={stoppingRun}
                onClick={() => void handleStopLiveRun()}
                aria-label="Stop live run"
              >
                <Square size={13} strokeWidth={2} />
                {showLabels && <span>Stop</span>}
              </button>
            </Tip>
          )}

          {sinceLastVisit && (
            <Tip
              title="Since last visit"
              detail={
                sinceLastVisit.hasUnseen
                  ? `${sinceLastVisit.blockingDecisions.length} blocking · ${sinceLastVisit.changesSinceLastVisit.newMessagesCount} new messages`
                  : "All caught up on this Teamup run"
              }
            >
              <button
                type="button"
                className={`sv-icon-pill ${showSinceLastVisit ? "is-active" : ""} ${
                  showLabels ? "labels-on" : ""
                }`}
                onClick={() => setShowSinceLastVisit((v) => !v)}
                aria-expanded={showSinceLastVisit}
                aria-label="Toggle Since last visit brief"
              >
                <Clock size={14.5} strokeWidth={1.75} />
                {sinceLastVisit.hasUnseen && <span className="sv-unseen-dot" aria-hidden="true" />}
                {showLabels && <span>Catch up</span>}
              </button>
            </Tip>
          )}

          <Tip
            title={subview === "trace" ? "Back to Active Runs" : "Open Live Trace & Message Box"}
            detail={
              subview === "trace"
                ? "Return to participant cards, team conversation, and review board"
                : "Inspect complete untruncated model reasoning, tool calls, and send mid-run messages"
            }
          >
            <button
              type="button"
              className={`sv-icon-pill ${subview === "trace" ? "is-active" : ""} ${
                showLabels ? "labels-on" : ""
              }`}
              onClick={() => setSubview((s) => (s === "room" ? "trace" : "room"))}
              aria-label={subview === "trace" ? "Back to Active Runs" : "Open Live Trace & Message Box"}
            >
              {subview === "trace" ? <ArrowLeft size={14.5} strokeWidth={1.75} /> : <Activity size={14.5} strokeWidth={1.75} />}
              {showLabels && <span>{subview === "trace" ? "Active runs" : "Live trace"}</span>}
            </button>
          </Tip>

          <Tip
            title={cameraSafe ? "Camera Safe: On" : "Camera Safe: Off"}
            detail="Display mask hides local paths, session IDs, and text locally without changing files"
          >
            <button
              type="button"
              className={`sv-icon-pill ${cameraSafe ? "is-active" : ""} ${
                showLabels ? "labels-on" : ""
              }`}
              onClick={() => setCameraSafe((v) => !v)}
              aria-pressed={cameraSafe}
              aria-label="Toggle Camera Safe display mask"
            >
              {cameraSafe ? <EyeOff size={14.5} strokeWidth={1.75} /> : <Eye size={14.5} strokeWidth={1.75} />}
              {showLabels && <span>Camera Safe</span>}
            </button>
          </Tip>

          <Tip title="Reload Run" detail="Re-read launches, board.sqlite, and traces from disk">
            <button
              type="button"
              className={`sv-icon-pill ${showLabels ? "labels-on" : ""}`}
              onClick={() => {
                if (detail) void loadDetail(detail.root.rootId, true);
                void loadList(true);
              }}
              aria-label="Reload Teamup run"
            >
              <RefreshCw
                size={14.5}
                strokeWidth={1.75}
                className={detailLoading || listLoading ? "sv-spin" : ""}
              />
              {showLabels && <span>Reload</span>}
            </button>
          </Tip>
        </div>
      </header>

      {/* Quiet Since Last Visit Catch-Up Card */}
      <AnimatePresence>
        {showSinceLastVisit && sinceLastVisit && (
          <motion.section
            className="sv-slv-card"
            aria-label="Since last visit brief"
            initial={{ opacity: 0, transform: "translateY(-6px)" }}
            animate={{ opacity: 1, transform: "translateY(0px)" }}
            exit={{ opacity: 0, transform: "translateY(-6px)" }}
            transition={{ duration: 0.16, ease: [0.23, 1, 0.32, 1] }}
          >
            <div className="sv-slv-head">
              <div className="sv-phead-left">
                <Clock size={14} strokeWidth={1.8} />
                <span className="sv-panel-title">Since last visit</span>
                <span className="sv-quiet-chip num">
                  {fmtNum(sinceLastVisit.blockingDecisions.length)} blocking ·{" "}
                  {fmtNum(sinceLastVisit.unresolvedDisagreements.length)} disagreements ·{" "}
                  {fmtNum(
                    sinceLastVisit.changesSinceLastVisit.newMessagesCount +
                      sinceLastVisit.changesSinceLastVisit.newFindingsCount +
                      sinceLastVisit.changesSinceLastVisit.newInterventionsCount
                  )}{" "}
                  new
                  {sinceLastVisit.cursor.latestRevisionSeq != null &&
                    ` · seq #${fmtNum(sinceLastVisit.cursor.lastRevisionSeq ?? 0)}→#${fmtNum(
                      sinceLastVisit.cursor.latestRevisionSeq
                    )}`}
                </span>
                {sinceLastVisit.sortDecision && (
                  <span className="sv-slv-tag">
                    {sinceLastVisit.sortDecision.whoseTurn} · {sinceLastVisit.sortDecision.rule}
                  </span>
                )}
              </div>
              <div className="sv-phead-right">
                <button
                  type="button"
                  className="sv-text-link"
                  disabled={ackingSinceLastVisit}
                  onClick={() => void handleAckSinceLastVisit()}
                >
                  <Check size={13} strokeWidth={2} />
                  <span>{ackingSinceLastVisit ? "Saving..." : "Mark caught up"}</span>
                </button>
                <button
                  type="button"
                  className="sv-mini-ic-btn"
                  onClick={() => setShowSinceLastVisit(false)}
                  aria-label="Close Since last visit brief"
                >
                  <X size={13.5} />
                </button>
              </div>
            </div>

            {/* Host-only Decision Card approval header (1-click jump into verbatim trace; consent separated) */}
            {sinceLastVisit.decisionCards && sinceLastVisit.decisionCards.length > 0 && (
              <div className="sv-dc-strip" role="region" aria-label="Decision Card approval header">
                {sinceLastVisit.decisionCards.slice(0, 4).map((card) => (
                  <div key={card.cardId} className="sv-dc-card">
                    <div className="sv-dc-main">
                      <div className="sv-dc-title-row">
                        <span
                          className={`sv-slv-tag ${
                            card.severity === "P0" || card.severity === "P1" || card.severity === "disagreement"
                              ? "is-red"
                              : "is-brass"
                          }`}
                        >
                          {card.severity}
                        </span>
                        <span>{card.title}</span>
                      </div>
                      <div className="sv-dc-summary">
                        {cameraSafe ? "[Camera Safe active]" : card.summary}
                      </div>
                    </div>
                    <div className="sv-dc-actions">
                      {card.actions.map((act) => {
                        const busyKey = `${card.cardId}:${act.id}`;
                        const isReadOnlyArchive = detail?.root.source === "rescue" && act.id !== "open_trace";
                        return (
                          <button
                            key={act.id}
                            type="button"
                            className={`sv-dc-btn ${act.id === "resolve_decision" ? "is-primary" : ""}`}
                            disabled={Boolean(cardActionBusy) || isReadOnlyArchive}
                            title={
                              isReadOnlyArchive
                                ? "Read-only archive snapshot"
                                : `${act.label} (${card.offerId})`
                            }
                            onClick={() => void handleDecisionCardAction(card, act.id)}
                          >
                            {cardActionBusy === busyKey ? "Working…" : act.label}
                          </button>
                        );
                      })}
                    </div>
                  </div>
                ))}
                {cardActionNotice && <div className="sv-dc-feedback">{cardActionNotice}</div>}
              </div>
            )}

            <div className="sv-slv-meta-row">
              <span>
                <strong>Last decision:</strong>{" "}
                {sinceLastVisit.fiveQuestions?.lastDecision
                  ? cameraSafe
                    ? "[Camera Safe active]"
                    : `${sinceLastVisit.fiveQuestions.lastDecision.kind} · ${sinceLastVisit.fiveQuestions.lastDecision.summary}`
                  : "None recorded yet"}
              </span>
              {sinceLastVisit.fiveQuestions?.continuesAutonomously &&
                sinceLastVisit.fiveQuestions.continuesAutonomously.length > 0 && (
                  <span>
                    <strong>Continuing autonomously:</strong>{" "}
                    {sinceLastVisit.fiveQuestions.continuesAutonomously
                      .map((c) => c.label)
                      .join(", ")}
                  </span>
                )}
            </div>

            {sinceLastVisit.repetitions && sinceLastVisit.repetitions.length > 0 && (
              <div className="sv-slv-col">
                <div className="sv-slv-label">Repeated tool evidence (3 failing / 10 working)</div>
                <ul className="sv-slv-list">
                  {sinceLastVisit.repetitions.slice(0, 4).map((rep) => (
                    <li key={rep.identity} className="sv-slv-item">
                      <span className={`sv-slv-tag ${rep.outcome === "failed" ? "is-red" : "is-brass"}`}>
                        {rep.count}x {rep.outcome}
                      </span>
                      <span>
                        {rep.toolName} · {cameraSafe ? "[Camera Safe active]" : rep.operationPreview}
                      </span>
                      <button
                        type="button"
                        className="sv-rep-jump"
                        onClick={() =>
                          jumpToDecisionTarget({
                            launchName: rep.first.launchName,
                            lineNo: rep.first.lineNo,
                          })
                        }
                      >
                        first L{rep.first.lineNo ?? "?"}
                      </button>
                      <button
                        type="button"
                        className="sv-rep-jump"
                        onClick={() =>
                          jumpToDecisionTarget({
                            launchName: rep.latest.launchName,
                            lineNo: rep.latest.lineNo,
                          })
                        }
                      >
                        latest L{rep.latest.lineNo ?? "?"}
                      </button>
                    </li>
                  ))}
                </ul>
              </div>
            )}

            <div className="sv-slv-grid">
              <div className="sv-slv-col">
                <div className="sv-slv-label">Blocking decisions</div>
                {sinceLastVisit.blockingDecisions.length === 0 ? (
                  <div className="sv-slv-empty">None blocking.</div>
                ) : (
                  <ul className="sv-slv-list">
                    {sinceLastVisit.blockingDecisions.slice(0, 5).map((item) => (
                      <li key={`${item.type}-${item.id}`} className="sv-slv-item">
                        <span className="sv-slv-tag is-brass">{item.severity || item.type.replace(/_/g, " ")}</span>
                        <span>{cameraSafe ? "[Camera Safe active]" : item.summary}</span>
                      </li>
                    ))}
                  </ul>
                )}
              </div>

              <div className="sv-slv-col">
                <div className="sv-slv-label">Unresolved disagreements</div>
                {sinceLastVisit.unresolvedDisagreements.length === 0 ? (
                  <div className="sv-slv-empty">No open vetoes or rejected findings.</div>
                ) : (
                  <ul className="sv-slv-list">
                    {sinceLastVisit.unresolvedDisagreements.slice(0, 5).map((item) => (
                      <li key={`${item.type}-${item.id}`} className="sv-slv-item">
                        <span className="sv-slv-tag is-red">{item.type.replace(/_/g, " ")}</span>
                        <span>{cameraSafe ? "[Camera Safe active]" : item.summary}</span>
                      </li>
                    ))}
                  </ul>
                )}
              </div>

              <div className="sv-slv-col">
                <div className="sv-slv-label">Recent changes</div>
                {sinceLastVisit.changesSinceLastVisit.items.length === 0 ? (
                  <div className="sv-slv-empty">No new board updates since your last cursor.</div>
                ) : (
                  <ul className="sv-slv-list">
                    {sinceLastVisit.changesSinceLastVisit.items.slice(0, 5).map((item) => (
                      <li key={`${item.type}-${item.id}`} className="sv-slv-item">
                        <span className="sv-slv-tag">{item.title}</span>
                        <span>{cameraSafe ? "[Camera Safe active]" : item.summary}</span>
                      </li>
                    ))}
                  </ul>
                )}
              </div>
            </div>

            <div className="sv-slv-next">
              <span className="sv-slv-next-k">Next action:</span>
              <span>{cameraSafe ? "[Camera Safe active]" : sinceLastVisit.nextAction}</span>
            </div>
          </motion.section>
        )}
      </AnimatePresence>

      {detailError && <div className="sv-error-inline">{detailError}</div>}
      {detailLoading && !detail && (
        <div className="sv-loading-glass">Loading Teamup replay and model reasoning traces...</div>
      )}

      {/* VIEW 1: CALM SUPERVISION ROOM (matching mockup_02_supervision.png + full-filled brand cards) */}
      {detail && subview === "room" && (
        <div className="sv-room">
          {/* Top Participant Strip: FULL-FILLED TenFour Brand Cards (NO border-left stripes!) */}
          <section className="sv-strip" aria-label="Participants">
            {stripLaunches.map((launch) => {
              const brand = getProductBrand(launch.provider || launch.agent);
              const tone = stateTone(launch.state);
              const bill = launch.canonicalBilling;
              const isSelected = selectedLaunchId === launch.launchId;
              const tipDetails = [
                launch.model || launch.provider,
                `${fmtNum(launch.stats.decodedEvents)} events, ${fmtNum(launch.stats.thinkingCount)} reasoning`,
                bill?.costUsd != null
                  ? `${fmtUsd(bill.costUsd, true)}${bill.dedupedDuplicateReports > 0 ? ` (${bill.dedupedDuplicateReports} dup collapsed)` : ""}`
                  : null,
              ]
                .filter(Boolean)
                .join(" · ");

              return (
                <article
                  key={launch.launchId}
                  className={`sv-member ${brand.cardClass} ${isSelected ? "is-focused" : ""}`}
                  onClick={() => openParticipantTrace(launch.launchId, "prompt")}
                >
                  <div className="sv-member-avatar">
                    <ProductMascot product={launch.provider || launch.agent} size={54} />
                  </div>

                  <div className="sv-member-body">
                    <div className="sv-member-top">
                      <h3 className="sv-member-name">{providerShortName(launch.provider)}</h3>
                      <div className="sv-member-actions" onClick={(e) => e.stopPropagation()}>
                        <Tip
                          title={`${providerShortName(launch.provider)} · ${launchRoleSubtitle(launch)}`}
                          detail={tipDetails}
                          meta={
                            launch.providerSessionId
                              ? `session ${maskDisplay(launch.providerSessionId, cameraSafe, "sid")}`
                              : `launch ${maskDisplay(launch.launchId, cameraSafe, "lid")}`
                          }
                          accentRgb={brand.accentRgb}
                        >
                          <button
                            type="button"
                            className="sv-member-ic-btn"
                            onClick={() => openParticipantTrace(launch.launchId, "prompt", "brief")}
                            aria-label={`Inspect ${providerShortName(launch.provider)} brief and billing`}
                          >
                            <FileText size={13.5} strokeWidth={1.75} />
                          </button>
                        </Tip>
                        <Tip
                          title="Open Reasoning Trace"
                          detail={`Inspect ${fmtNum(launch.stats.decodedEvents)} untruncated trace events`}
                          meta={launch.model || undefined}
                          accentRgb={brand.accentRgb}
                        >
                          <button
                            type="button"
                            className="sv-member-ic-btn"
                            onClick={() => openParticipantTrace(launch.launchId, "prompt")}
                            aria-label={`Open ${providerShortName(launch.provider)} trace`}
                          >
                            <ArrowUpRight size={14} strokeWidth={1.85} />
                          </button>
                        </Tip>
                      </div>
                    </div>

                    <div className="sv-member-sub">
                      {shortModelName(launch.model, providerShortName(launch.provider))} ·{" "}
                      {launchRoleSubtitle(launch)}
                    </div>

                    <div className="sv-member-foot">
                      <span className="sv-member-status">
                        <span className={`sv-status-dot is-${tone}`} />
                        <span>{stateLabel(launch.state)}</span>
                      </span>
                      <WaveBars active={tone === "jade"} />
                    </div>
                  </div>
                </article>
              );
            })}

            {detail.launches.length > stripLaunches.length && (
              <Tip
                title={`All ${fmtNum(detail.launches.length)} Launches`}
                detail="Open Trace Drill-Down to browse every historical launch in this repository"
              >
                <button
                  type="button"
                  className="sv-member-more"
                  onClick={() => openParticipantTrace(null, "prompt")}
                >
                  <span className="sv-member-more-num num">
                    +{fmtNum(detail.launches.length - stripLaunches.length)}
                  </span>
                  <span className="sv-member-more-lbl">more</span>
                </button>
              </Tip>
            )}
          </section>

          {/* 2-Column Stage Below (1.8fr / 1fr matching mockup_02_supervision.png) */}
          <div className="sv-twopane">
            {/* Left: Team Conversation Glass Panel */}
            <section className="sv-panel sv-feed" aria-label="Team conversation">
              <div className="sv-phead">
                <div className="sv-phead-left">
                  <h2 className="sv-panel-title">Team conversation</h2>
                  {detail.board.exists && (
                    <Tip
                      title="board.sqlite connected"
                      detail={`${fmtNum(detail.board.stats.messages)} messages, ${fmtNum(detail.board.stats.traceAnchors)} trace anchors, ${fmtNum(detail.board.stats.findings)} findings`}
                      meta={detail.board.boardSha256 ? `sha256:${detail.board.boardSha256.slice(0, 12)}` : undefined}
                    >
                      <span className="sv-quiet-chip">
                        <Database size={12} strokeWidth={1.7} />
                        <span>board.sqlite</span>
                      </span>
                    </Tip>
                  )}
                </div>

                <div className="sv-phead-right">
                  <Tip
                    title="Board Messages"
                    detail={`${fmtNum(detail.board.messages.length)} cross-agent messages from board.sqlite`}
                  >
                    <button
                      type="button"
                      className={`sv-mini-ic-btn ${feedMode === "board" ? "is-active" : ""}`}
                      onClick={() => setFeedMode("board")}
                      aria-label="Show board messages"
                    >
                      <MessageSquareText size={13.5} strokeWidth={1.7} />
                      {showLabels && <span>Board</span>}
                    </button>
                  </Tip>
                  <Tip
                    title="Launch Exchanges"
                    detail={`${fmtNum(detail.launches.length)} launch brief and reply exchanges`}
                  >
                    <button
                      type="button"
                      className={`sv-mini-ic-btn ${feedMode === "exchanges" ? "is-active" : ""}`}
                      onClick={() => setFeedMode("exchanges")}
                      aria-label="Show launch exchanges"
                    >
                      <Terminal size={13.5} strokeWidth={1.7} />
                      {showLabels && <span>Exchanges</span>}
                    </button>
                  </Tip>
                </div>
              </div>

              <div className="sv-messages">
                {feedMode === "board" ? (
                  detail.board.messages.length === 0 ? (
                    <div className="sv-empty-quiet">
                      No board.sqlite messages in this root. Switch to Launch Exchanges above or click any
                      participant card to inspect its trace.
                    </div>
                  ) : (
                    detail.board.messages.map((msg) => (
                      <div key={String(msg.id)} className="sv-event-row">
                        <div className="sv-event-avatar">
                          <ProductMascot product={msg.sender} size={32} />
                        </div>
                        <div className="sv-event-content">
                          <div className="sv-event-head">
                            <span className="sv-event-sender">{msg.sender}</span>
                            {msg.recipient && (
                              <>
                                <span className="sv-arrow">-&gt;</span>
                                <span className="sv-event-recip">{msg.recipient}</span>
                              </>
                            )}
                            <span className="sv-event-time num">
                              {compactTime(msg.tsUtc) || compactDate(msg.tsUtc)}
                            </span>
                            <Tip title="Open in Trace Drill-Down" detail="Inspect surrounding reasoning trace">
                              <button
                                type="button"
                                className="sv-trace-inline-btn"
                                onClick={() => openParticipantTrace(null, "prompt")}
                                aria-label="Open trace"
                              >
                                <Activity size={13} strokeWidth={1.75} />
                                {showLabels && <span>Trace</span>}
                              </button>
                            </Tip>
                          </div>

                          <p className="sv-event-text">
                            {cameraSafe
                              ? `[Camera Safe active: ${fmtNum(msg.body.length)} chars hidden locally]`
                              : msg.body}
                          </p>

                          {msg.traceAnchors.length > 0 && (
                            <div className="sv-anchor-stack">
                              {msg.traceAnchors.map((anchor, idx) => (
                                <button
                                  key={idx}
                                  type="button"
                                  className="sv-anchor-row"
                                  onClick={() => handleJumpTraceAnchor(anchor)}
                                >
                                  <Sparkles size={12} strokeWidth={1.75} className="sv-anchor-ic" />
                                  <span className="code-mono sv-anchor-ref">
                                    {anchor.label ||
                                      anchor.ref ||
                                      (anchor.session_id
                                        ? `${anchor.session_id.slice(0, 8)}#${anchor.locator || "trace"}`
                                        : anchor.path || "trace")}
                                  </span>
                                  {(anchor.excerpt || msg.quotedReasoningExcerpts[idx]) && (
                                    <span className="sv-anchor-quote">
                                      {cameraSafe
                                        ? "[Camera Safe active]"
                                        : `"${anchor.excerpt || msg.quotedReasoningExcerpts[idx]}"`}
                                    </span>
                                  )}
                                  <ChevronRight size={13} className="sv-anchor-chev" />
                                </button>
                              ))}
                            </div>
                          )}

                          {msg.traceAnchors.length === 0 && msg.quotedReasoningExcerpts.length > 0 && (
                            <div className="sv-anchor-stack">
                              {msg.quotedReasoningExcerpts.map((ex, idx) => (
                                <button
                                  key={idx}
                                  type="button"
                                  className="sv-anchor-row"
                                  onClick={() => openParticipantTrace(null, "prompt")}
                                >
                                  <Link2 size={12} strokeWidth={1.75} className="sv-anchor-ic" />
                                  <span className="sv-anchor-quote">
                                    {cameraSafe ? "[Camera Safe active]" : `"${ex}"`}
                                  </span>
                                  <ChevronRight size={13} className="sv-anchor-chev" />
                                </button>
                              ))}
                            </div>
                          )}
                        </div>
                      </div>
                    ))
                  )
                ) : detail.launches.length === 0 ? (
                  <div className="sv-empty-quiet">No launch exchanges recorded in this root.</div>
                ) : (
                  detail.launches.slice(0, 24).map((launch) => {
                    const tone = stateTone(launch.state);
                    const preview = firstMeaningfulSnippet(launch.replyPreview || launch.promptPreview);
                    return (
                      <div
                        key={launch.launchId}
                        className="sv-event-row is-clickable"
                        onClick={() => openParticipantTrace(launch.launchId, "prompt")}
                      >
                        <div className="sv-event-avatar">
                          <ProductMascot product={launch.provider || launch.agent} size={32} />
                        </div>
                        <div className="sv-event-content">
                          <div className="sv-event-head">
                            <span className="sv-event-sender">
                              {providerShortName(launch.provider)}
                            </span>
                            <span className="sv-event-recip">{launchRoleSubtitle(launch)}</span>
                            <span className={`sv-inline-dot is-${tone}`} />
                            <span className="sv-event-time num">
                              {compactTime(launch.startedUtc) || compactDate(launch.startedUtc)}
                            </span>
                            <Tip
                              title="Open Participant Trace"
                              detail={`${fmtNum(launch.stats.decodedEvents)} events · ${fmtNum(launch.stats.thinkingCount)} reasoning`}
                            >
                              <button
                                type="button"
                                className="sv-trace-inline-btn"
                                onClick={(e) => {
                                  e.stopPropagation();
                                  openParticipantTrace(launch.launchId, "prompt");
                                }}
                                aria-label="Open participant trace"
                              >
                                <Activity size={13} strokeWidth={1.75} />
                                {showLabels && <span>Trace</span>}
                              </button>
                            </Tip>
                          </div>

                          <p className="sv-event-text">
                            {cameraSafe
                              ? `[Camera Safe active: ${fmtNum(launch.replyChars || launch.promptChars)} chars]`
                              : preview || `${stateLabel(launch.state)} (${fmtNum(launch.stats.decodedEvents)} trace events captured)`}
                          </p>
                        </div>
                      </div>
                    );
                  })
                )}
              </div>

              <div className="sv-panel-foot">
                <span className="num">
                  {feedMode === "board"
                    ? `${fmtNum(detail.board.messages.length)} messages · ${fmtNum(detail.board.stats.traceAnchors)} trace anchors`
                    : `${fmtNum(detail.launches.length)} launches · ${fmtNum(detail.summary.decodedEventCount)} trace events`}
                </span>
                <button
                  type="button"
                  className="sv-text-link"
                  onClick={() => openParticipantTrace(detail.launches[0]?.launchId || null, "prompt")}
                >
                  <span>Open participant trace</span>
                  <ChevronRight size={13.5} />
                </button>
              </div>
            </section>

            {/* Right: Review Board + Deduped Usage (calm stacked glass panels) */}
            <div className="sv-board-col">
              {/* Review Board */}
              <section className="sv-panel sv-board-panel" aria-label="Review board">
                <div className="sv-phead">
                  <h2 className="sv-panel-title">Review board</h2>
                  <div className="sv-phead-right">
                    {detail.board.findings.length > 0 ? (
                      <>
                        <Tip title="Filter Findings" detail="Show all findings">
                          <button
                            type="button"
                            className={`sv-mini-ic-btn ${findingFilter === "all" ? "is-active" : ""}`}
                            onClick={() => setFindingFilter("all")}
                          >
                            <span className="num">{fmtNum(detail.board.findings.length)}</span>
                          </button>
                        </Tip>
                        {openFindingsCount > 0 && (
                          <Tip title="Open Findings" detail="Filter to open review items">
                            <button
                              type="button"
                              className={`sv-quiet-chip is-brass ${findingFilter === "open" ? "is-active" : ""}`}
                              onClick={() =>
                                setFindingFilter((cur) => (cur === "open" ? "all" : "open"))
                              }
                            >
                              <span className="num">{openFindingsCount} open</span>
                            </button>
                          </Tip>
                        )}
                      </>
                    ) : (
                      <span className="sv-quiet-chip">Open brief</span>
                    )}
                  </div>
                </div>

                <div className="sv-board-body">
                  {detail.board.findings.length === 0 ? (
                    <div className="sv-board-empty">
                      <p>
                        Open cross-lab architecture review. Launches and full reasoning traces are captured
                        without board.sqlite finding rows.
                      </p>
                      <button
                        type="button"
                        className="sv-evidence-row"
                        onClick={() => openParticipantTrace(detail.launches[0]?.launchId || null, "prompt")}
                      >
                        <Activity size={15} strokeWidth={1.7} />
                        <div className="sv-evidence-copy">
                          <strong>Inspect captured traces</strong>
                          <span className="num">
                            {fmtNum(detail.summary.decodedEventCount)} events ·{" "}
                            {fmtNum(detail.summary.thinkingCount)} reasoning
                          </span>
                        </div>
                        <ChevronRight size={14} className="sv-evidence-chev" />
                      </button>
                    </div>
                  ) : (
                    <div className="sv-findings-scroll">
                      {filteredFindings.slice(0, 12).map((finding) => (
                        <article key={String(finding.id)} className="sv-finding-item">
                          <div className="sv-finding-eyebrow">
                            <span className="sv-finding-sev">{finding.severity || "NOTE"}</span>
                            <span>·</span>
                            <span className="num">Finding {finding.id}</span>
                            {finding.round != null && (
                              <>
                                <span>·</span>
                                <span className="num">Round {finding.round}</span>
                              </>
                            )}
                            <span className={`sv-finding-state is-${stateTone(finding.state)}`}>
                              {stateLabel(finding.state)}
                            </span>
                          </div>
                          <p className="sv-finding-desc">
                            {cameraSafe
                              ? `[Camera Safe active: ${fmtNum(finding.body.length)} chars]`
                              : finding.body}
                          </p>
                          <button
                            type="button"
                            className="sv-evidence-row tu-proof-btn"
                            onClick={() => setInspectedProof(finding)}
                          >
                            <FileCode2 size={15} strokeWidth={1.7} />
                            <div className="sv-evidence-copy">
                              <strong>Inspect proof</strong>
                              <span className="code-mono">
                                {maskDisplay(finding.location || finding.key, cameraSafe, "file")}
                              </span>
                            </div>
                            <ChevronRight size={14} className="sv-evidence-chev" />
                          </button>
                        </article>
                      ))}
                    </div>
                  )}
                </div>
              </section>

              {/* Calm Deduped Usage Ledger Panel */}
              <section className="sv-panel sv-usage-panel" aria-label="Usage ledger">
                <div className="sv-phead">
                  <div className="sv-phead-left">
                    <h2 className="sv-panel-title">Usage ledger</h2>
                    <Tip
                      title="Deduplicated Cost Accounting"
                      detail={
                        detail.usageSummary.hasCumulativeResumedCost
                          ? "Resumed sessions emit cumulative totals; TF Insights records each launch separately and collapses duplicate reports."
                          : "Each launch cost observation is deduplicated once per launch."
                      }
                      meta={
                        detail.usageSummary.dedupedDuplicateReports > 0
                          ? `${detail.usageSummary.dedupedDuplicateReports} duplicate reports collapsed`
                          : undefined
                      }
                    >
                      <button type="button" className="sv-inline-info" aria-label="Usage ledger rules">
                        <Info size={13.5} strokeWidth={1.7} />
                      </button>
                    </Tip>
                  </div>
                  <span className="sv-usage-hero num">
                    {fmtUsd(
                      activeBilling?.costUsd ?? detail.usageSummary.dedupedTotalCostUsd,
                      true
                    )}
                  </span>
                </div>

                {detail.billingObservations.length > 1 && (
                  <div className="sv-billing-switcher">
                    {detail.billingObservations.slice(0, 6).map((b, idx) => (
                      <Tip
                        key={b.billingId}
                        title={b.launchName || b.launchId}
                        detail={`${b.costScope}${b.dedupedDuplicateReports > 0 ? ` · ${b.dedupedDuplicateReports} dup collapsed` : ""}`}
                      >
                        <button
                          type="button"
                          className={`sv-billing-dot-btn ${selectedBillingIdx === idx ? "is-active" : ""}`}
                          onClick={() => setSelectedBillingIdx(idx)}
                        >
                          <ProductMascot product={b.provider} size={15} />
                          <span className="num">
                            {b.costUsd != null
                              ? fmtUsd(b.costUsd, true)
                              : b.outputTokens != null
                              ? `${fmtNum(b.outputTokens)} tok`
                              : "tokens"}
                          </span>
                        </button>
                      </Tip>
                    ))}
                  </div>
                )}

                {activeBilling ? (
                  <dl className="sv-usage-dl num">
                    <div>
                      <dt>Input</dt>
                      <dd>{fmtNum(activeBilling.inputTokens)}</dd>
                    </div>
                    <div>
                      <dt>Output</dt>
                      <dd>{fmtNum(activeBilling.outputTokens)}</dd>
                    </div>
                    <div>
                      <dt>Cache read</dt>
                      <dd>{fmtNum(activeBilling.cacheReadInputTokens)}</dd>
                    </div>
                    <div>
                      <dt>Cache write</dt>
                      <dd>{fmtNum(activeBilling.cacheCreationInputTokens)}</dd>
                    </div>
                  </dl>
                ) : (
                  <div className="sv-empty-quiet">No token billing rows emitted for this root.</div>
                )}

                {activeBilling && (
                  <div className="sv-usage-note">
                    {activeBilling.dedupedDuplicateReports > 0
                      ? `${activeBilling.dedupedDuplicateReports} duplicate cost report collapsed · counted once.`
                      : activeBilling.costScope === "session_cumulative_reported"
                      ? "Cumulative total for resumed provider session."
                      : "Verified per-launch usage report."}
                  </div>
                )}
              </section>
            </div>
          </div>
        </div>
      )}

      {/* VIEW 2: TRACE DRILL-DOWN (Participants | Full Trace | Optional Brief & Provenance Dossier) */}
      {detail && subview === "trace" && (
        <div className={`sv-trace-grid ${dossierOpen ? "" : "is-two-col"}`} aria-label="Participant Trace Drill-Down">
          {/* Left Rail: Full-Fill Provider Participants */}
          <aside className="sv-panel sv-trace-rail">
            <div className="sv-phead">
              <h2 className="sv-panel-title">Participants</h2>
              <Tip title="Show All Launches" detail="Combine trace events across all launches">
                <button
                  type="button"
                  className={`sv-mini-ic-btn ${selectedLaunchId === null ? "is-active" : ""}`}
                  onClick={() => setSelectedLaunchId(null)}
                >
                  <span className="num">All</span>
                </button>
              </Tip>
            </div>

            <div className="sv-trace-rail-list">
              {detail.launches.map((l) => {
                const isActive = selectedLaunchId === l.launchId;
                const tone = stateTone(l.state);
                const brand = getProductBrand(l.provider || l.agent);
                return (
                  <button
                    key={l.launchId}
                    type="button"
                    className={`sv-rail-item ${brand.cardClass} ${isActive ? "is-active" : ""}`}
                    onClick={() => setSelectedLaunchId(l.launchId)}
                  >
                    <ProductMascot product={l.provider || l.agent} size={28} />
                    <div className="sv-rail-item-copy">
                      <div className="sv-rail-item-top">
                        <strong>{providerShortName(l.provider)}</strong>
                        <span className="num">{fmtNum(l.stats.decodedEvents)}</span>
                      </div>
                      <div className="sv-rail-item-sub">
                        <span className={`sv-inline-dot is-${tone}`} />
                        <span>{launchRoleSubtitle(l)}</span>
                      </div>
                    </div>
                  </button>
                );
              })}
            </div>

            <div className="sv-panel-foot">
              <button type="button" className="sv-text-link" onClick={() => setSubview("room")}>
                <ArrowLeft size={13.5} />
                <span>Back to supervision</span>
              </button>
            </div>
          </aside>

          {/* Center Panel: Untruncated Model Reasoning Trace Stream */}
          <section className="sv-panel sv-trace-stream-panel">
            <div className="sv-phead sv-trace-phead">
              <div className="sv-phead-left">
                <h2 className="sv-panel-title">Model reasoning trace</h2>
                <span className="sv-quiet-chip num">
                  {fmtNum(filteredEvents.length)} / {fmtNum(detail.totalEvents)}
                </span>
              </div>

              {/* Icon-only INV-02 trace layer toggles (ALL default true) wrapped in <Tip> */}
              <div className="sv-trace-controls">
                <Tip title="Model Reasoning" detail={`${fmtNum(bucketCounts.thinking)} reasoning steps (default visible per INV-02)`}>
                  <button
                    type="button"
                    className={`sv-mini-ic-btn ${showThinking ? "is-active" : ""}`}
                    onClick={() => setShowThinking((v) => !v)}
                    aria-pressed={showThinking}
                    aria-label="Toggle reasoning traces"
                  >
                    <Cpu size={13.5} strokeWidth={1.7} />
                    {showLabels && <span className="num">{bucketCounts.thinking}</span>}
                  </button>
                </Tip>
                <Tip title="Tool Calls & Results" detail={`${fmtNum(bucketCounts.tool)} tool steps`}>
                  <button
                    type="button"
                    className={`sv-mini-ic-btn ${showTools ? "is-active" : ""}`}
                    onClick={() => setShowTools((v) => !v)}
                    aria-pressed={showTools}
                    aria-label="Toggle tool events"
                  >
                    <Wrench size={13.5} strokeWidth={1.7} />
                    {showLabels && <span className="num">{bucketCounts.tool}</span>}
                  </button>
                </Tip>
                <Tip title="Agent Replies" detail={`${fmtNum(bucketCounts.agent)} reply blocks`}>
                  <button
                    type="button"
                    className={`sv-mini-ic-btn ${showModel ? "is-active" : ""}`}
                    onClick={() => setShowModel((v) => !v)}
                    aria-pressed={showModel}
                    aria-label="Toggle agent replies"
                  >
                    <MessageSquareText size={13.5} strokeWidth={1.7} />
                    {showLabels && <span className="num">{bucketCounts.agent}</span>}
                  </button>
                </Tip>
                <Tip title="Prompts" detail={`${fmtNum(bucketCounts.user)} prompt blocks`}>
                  <button
                    type="button"
                    className={`sv-mini-ic-btn ${showUser ? "is-active" : ""}`}
                    onClick={() => setShowUser((v) => !v)}
                    aria-pressed={showUser}
                    aria-label="Toggle prompts"
                  >
                    <User size={13.5} strokeWidth={1.7} />
                    {showLabels && <span className="num">{bucketCounts.user}</span>}
                  </button>
                </Tip>
                <Tip title="System Context" detail={`${fmtNum(bucketCounts.system)} system rows`}>
                  <button
                    type="button"
                    className={`sv-mini-ic-btn ${showSystem ? "is-active" : ""}`}
                    onClick={() => setShowSystem((v) => !v)}
                    aria-pressed={showSystem}
                    aria-label="Toggle system records"
                  >
                    <Layers size={13.5} strokeWidth={1.7} />
                    {showLabels && <span className="num">{bucketCounts.system}</span>}
                  </button>
                </Tip>
                <Tip title="Metadata" detail={`${fmtNum(bucketCounts.meta)} meta records`}>
                  <button
                    type="button"
                    className={`sv-mini-ic-btn ${showMeta ? "is-active" : ""}`}
                    onClick={() => setShowMeta((v) => !v)}
                    aria-pressed={showMeta}
                    aria-label="Toggle metadata records"
                  >
                    <Info size={13.5} strokeWidth={1.7} />
                    {showLabels && <span className="num">{bucketCounts.meta}</span>}
                  </button>
                </Tip>
                <Tip title={dossierOpen ? "Hide Brief & Dossier" : "Show Brief & Dossier"} detail="Toggle right-side launch brief, SHA-256 digests, and billing panel">
                  <button
                    type="button"
                    className={`sv-mini-ic-btn ${dossierOpen ? "is-active" : ""}`}
                    onClick={() => setDossierOpen((v) => !v)}
                    aria-pressed={dossierOpen}
                    aria-label="Toggle launch brief and provenance panel"
                  >
                    <FileText size={13.5} strokeWidth={1.7} />
                  </button>
                </Tip>
              </div>
            </div>

            <div className="sv-trace-search-bar">
              <div className="sv-search-field">
                <Search size={13} strokeWidth={1.7} className="sv-search-ic" />
                <input
                  type="text"
                  className="sv-search-input"
                  value={traceSearch}
                  onChange={(e) => setTraceSearch(e.target.value)}
                  placeholder="Filter trace text, tools, locators..."
                  aria-label="Filter trace events"
                />
              </div>
              <Tip
                title={
                  followLive
                    ? "Live tail lock active"
                    : sseConnected
                    ? "Click to lock onto live edge"
                    : "Jump to latest event"
                }
                detail={
                  followLive
                    ? "Automatically scrolls to the newest incoming event. Click to pause."
                    : `Expands all ${fmtNum(filteredEvents.length)} events and snaps to the newest communication.`
                }
              >
                <button
                  type="button"
                  className={`sv-quiet-chip ${followLive ? "is-jade" : backlogCount > 0 ? "is-red" : ""}`}
                  aria-pressed={followLive}
                  onClick={() => {
                    if (followLive) {
                      setFollowLive(false);
                    } else {
                      jumpToLiveEdge();
                    }
                  }}
                >
                  <span
                    className={`sv-inline-dot ${
                      followLive ? "is-jade" : sseConnected ? "is-brass" : "is-muted"
                    }`}
                  />
                  <span>
                    {followLive
                      ? "Live · Locked"
                      : backlogCount > 0
                      ? `Live (+${backlogCount})`
                      : sseConnected
                      ? "Follow Live"
                      : "Jump to latest"}
                  </span>
                  {!followLive && <ArrowDown size={11.5} />}
                </button>
              </Tip>
            </div>

            {pinFeedback && <div className="sv-pin-toast">{pinFeedback}</div>}

            <div
              ref={traceStepsRef}
              className="sv-trace-steps"
              onScroll={(e) => {
                if (Date.now() < programmaticScrollUntilRef.current) return;
                const el = e.currentTarget;
                const nearBottom = el.scrollHeight - el.scrollTop - el.clientHeight < 64;
                isScrolledUpRef.current = !nearBottom;
                if (!nearBottom && followLive) {
                  setFollowLive(false);
                } else if (nearBottom && backlogCount > 0) {
                  setBacklogCount(0);
                }
              }}
            >
              {filteredEvents.length === 0 ? (
                <div className="sv-empty-quiet">No trace events match this filter.</div>
              ) : (
                <>
                  {renderedEvents.map((rawEv) => {
                    const ev = fullEvents[rawEv.eventId] || rawEv;
                    return (
                      <TraceStepCard
                        key={ev.eventId}
                        ev={ev}
                        isHighlighted={highlightedEventId === ev.eventId}
                        isSteerTarget={steerAnchorEvent?.eventId === ev.eventId}
                        isPinned={Boolean(pinnedIds[ev.eventId])}
                        isPinning={Boolean(pinningIds[ev.eventId])}
                        isTruncated={
                          !fullEvents[rawEv.eventId] && (ev.textTruncated || ev.contentTruncated)
                        }
                        isLoadingFull={Boolean(loadingFullIds[ev.eventId])}
                        cameraSafe={cameraSafe}
                        showLabels={showLabels}
                        onSteer={handleSelectSteerEvent}
                        onPin={handlePinTraceAnchorStable}
                        onLoadFull={handleLoadFullEventStable}
                      />
                    );
                  })}
                  {renderWindow < filteredEvents.length && (
                    <div ref={renderSentinelRef} className="sv-load-more">
                      <button
                        type="button"
                        className="sv-text-link"
                        onClick={() => setRenderWindow(filteredEvents.length)}
                      >
                        Showing {fmtNum(renderedEvents.length)} of {fmtNum(filteredEvents.length)} ·
                        Scroll or click to render all
                      </button>
                    </div>
                  )}
                </>
              )}

              {detail.events.length < detail.totalEvents && (
                <div className="sv-load-more">
                  <button
                    type="button"
                    className="sv-text-link"
                    disabled={loadingMoreEvents}
                    onClick={() => void handleLoadMoreEvents()}
                  >
                    {loadingMoreEvents
                      ? "Loading next slice..."
                      : `Load more events (${fmtNum(detail.totalEvents - detail.events.length)} remaining)`}
                  </button>
                </div>
              )}
            </div>

            {/* Phase 3B Live Interjection Composer (live runs only; archived/completed snapshots show clean status) */}
            {detail.root.source !== "live" && !liveStatus?.active ? (
              <div className="sv-steer-dock" aria-label="Archived snapshot notice">
                <div className="sv-empty-quiet" style={{ padding: "4px 2px", textAlign: "left" }}>
                  Archived or completed run ({detail.root.source}). Launch a New Chat or open an active live run to interject.
                </div>
              </div>
            ) : (
            <div className="sv-steer-dock" aria-label="Live Interjection Composer">
              <div className="sv-steer-meta-row">
                <div className="sv-steer-target-pill">
                  <CornerDownRight size={12.5} strokeWidth={1.85} />
                  <span>
                    {steerAnchorEvent
                      ? `${providerShortName(steerAnchorEvent.provider)} · L${steerAnchorEvent.lineNo}`
                      : activeLaunch
                      ? `${providerShortName(activeLaunch.provider)} · ${launchRoleSubtitle(activeLaunch)}`
                      : "Active team"}
                  </span>
                  {steerAnchorEvent && (
                    <button
                      type="button"
                      className="sv-steer-clear-btn"
                      onClick={() => setSteerAnchorEvent(null)}
                      aria-label="Clear quoted step"
                    >
                      <X size={11} />
                    </button>
                  )}
                </div>

                <div className="sv-steer-modes" role="group" aria-label="Delivery mode">
                  {(
                    [
                      ["next_turn_queue", "Next turn"],
                      ["turn_steer", "Mid-turn"],
                      ["board_correction_only", "Board note"],
                    ] as const
                  ).map(([val, lbl]) => (
                    <button
                      key={val}
                      type="button"
                      className={`sv-steer-mode-btn ${steerMode === val ? "is-active" : ""}`}
                      onClick={() => setSteerMode(val)}
                    >
                      {lbl}
                    </button>
                  ))}
                </div>
              </div>

              {steerAnchorEvent?.text && (
                <div className="sv-steer-quote-preview">
                  {cameraSafe
                    ? `[Camera Safe active: ${fmtNum(steerAnchorEvent.text.length)} chars]`
                    : steerAnchorEvent.text.slice(0, 180)}
                </div>
              )}

              <div className="sv-steer-input-row">
                <textarea
                  className="sv-steer-input"
                  rows={2}
                  value={steerText}
                  disabled={steerSubmitting || detail.root.source === "rescue"}
                  onChange={(e) => setSteerText(e.target.value)}
                  onKeyDown={(e) => {
                    if ((e.metaKey || e.ctrlKey) && e.key === "Enter") {
                      e.preventDefault();
                      void handleSubmitSteer();
                    }
                  }}
                  placeholder={
                    detail.root.source === "rescue"
                      ? "Read-only archive snapshot (launch a live Teamup run to steer)"
                      : "Interject or steer this agent... (Cmd+Enter to send)"
                  }
                />
                <button
                  type="button"
                  className="sv-steer-send-btn"
                  disabled={
                    steerSubmitting ||
                    !steerText.trim() ||
                    detail.root.source === "rescue"
                  }
                  onClick={() => void handleSubmitSteer()}
                >
                  <Send size={13.5} strokeWidth={1.85} />
                  <span>{steerSubmitting ? "Sending" : "Steer"}</span>
                </button>
              </div>

              {steerReceipt && (
                <div className={`sv-steer-receipt ${steerReceipt.ok ? "is-ok" : "is-err"}`}>
                  <span className="sv-steer-state-chip">
                    {steerReceipt.state}
                  </span>
                  <span>{steerReceipt.detail}</span>
                </div>
              )}

              {interventions.length > 0 && (
                <div className="sv-steer-history">
                  {interventions.slice(0, 3).map((iv) => {
                    const stage = iv.delivery_stage || iv.state;
                    const verifiedStage =
                      iv.steered ||
                      stage === "accepted" ||
                      stage === "recorded" ||
                      stage === "handled";
                    const errorStage =
                      iv.state === "rejected" || iv.state === "outcome_unknown" || iv.state === "expired";
                    const titleParts = [
                      `Stage: ${stage} (${iv.state})`,
                      iv.transcript_entry_id ? `Transcript entry: ${iv.transcript_entry_id}` : null,
                      iv.handled_launch_id ? `Handled by: ${iv.handled_launch_id}` : null,
                    ].filter(Boolean);
                    return (
                      <span
                        key={iv.intervention_id}
                        className="sv-steer-hist-chip"
                        title={titleParts.join(" · ")}
                      >
                        <span
                          className={`sv-inline-dot ${
                            verifiedStage ? "is-jade" : errorStage ? "is-red" : "is-brass"
                          }`}
                        />
                        <span className="code-mono">{stage}</span>
                        <span>
                          {cameraSafe ? "[masked]" : iv.correction_text.slice(0, 48)}
                        </span>
                      </span>
                    );
                  })}
                </div>
              )}
            </div>
            )}
          </section>

          {/* Right Panel: Launch Brief, Provenance Digests, and Isolated Deliverable */}
          {dossierOpen && (
          <aside className="sv-panel sv-trace-side">
            <div className="sv-phead">
              <div className="sv-phead-left">
                <FileText size={15} strokeWidth={1.7} />
                <h2 className="sv-panel-title">
                  {traceMetaTab === "prompt"
                    ? "Launch Brief"
                    : traceMetaTab === "meta"
                    ? "Provenance"
                    : "Final Reply"}
                </h2>
              </div>
              <div className="sv-phead-right">
                <Tip title="Launch Brief & Provenance" detail="Exact instructions sent to this participant plus session IDs and billing">
                  <button
                    type="button"
                    className={`sv-mini-ic-btn ${traceMetaTab === "prompt" ? "is-active" : ""}`}
                    onClick={() => setTraceMetaTab("prompt")}
                    aria-label="Show launch brief"
                  >
                    <FileText size={13} />
                  </button>
                </Tip>
                <Tip title="Provenance & Digests" detail="Inspect Launch ID, Session ID, SHA-256, and deduped billing">
                  <button
                    type="button"
                    className={`sv-mini-ic-btn ${traceMetaTab === "meta" ? "is-active" : ""}`}
                    onClick={() => setTraceMetaTab("meta")}
                    aria-label="Show session metadata"
                  >
                    <Info size={13} />
                  </button>
                </Tip>
                <Tip title="Isolated Final Reply" detail="Read only the participant's final reply without scrolling tool calls">
                  <button
                    type="button"
                    className={`sv-mini-ic-btn ${traceMetaTab === "reply" ? "is-active" : ""}`}
                    onClick={() => setTraceMetaTab("reply")}
                    aria-label="Show isolated final reply"
                  >
                    <MessageSquareText size={13} />
                  </button>
                </Tip>
                <Tip title="Hide Brief Panel" detail="Expand trace stream to full width">
                  <button
                    type="button"
                    className="sv-mini-ic-btn"
                    onClick={() => setDossierOpen(false)}
                    aria-label="Hide right panel"
                  >
                    <X size={13} />
                  </button>
                </Tip>
              </div>
            </div>

            {activeLaunch ? (
              <div className="sv-trace-side-body">
                {traceMetaTab === "prompt" && (
                  <>
                    <dl className="sv-meta-dl sv-dossier-strip">
                      <div>
                        <dt>Participant</dt>
                        <dd className="code-mono">
                          {providerShortName(activeLaunch.provider)} · {activeLaunch.model || "default"} · {stateLabel(activeLaunch.state)}
                        </dd>
                      </div>
                      {activeLaunch.canonicalBilling && (
                        <div>
                          <dt>Deduped Cost</dt>
                          <dd className="num">
                            {fmtUsd(activeLaunch.canonicalBilling.costUsd, true)} · {fmtNum(activeLaunch.stats.decodedEvents)} events
                          </dd>
                        </div>
                      )}
                      {activeLaunch.providerSessionId && (
                        <div>
                          <dt>Session ID</dt>
                          <dd className="code-mono">
                            {maskDisplay(activeLaunch.providerSessionId, cameraSafe, "session")}
                          </dd>
                        </div>
                      )}
                    </dl>
                    <pre className="sv-side-pre">
                      {activeLaunch.promptPreview
                        ? cameraSafe
                          ? `[Camera Safe active: ${fmtNum(activeLaunch.promptChars)} chars]`
                          : activeLaunch.promptPreview
                        : "No launch brief snapshot stored for this participant."}
                    </pre>
                  </>
                )}
                {traceMetaTab === "reply" && (
                  <pre className="sv-side-pre">
                    {activeLaunch.replyPreview
                      ? cameraSafe
                        ? `[Camera Safe active: ${fmtNum(activeLaunch.replyChars)} chars]`
                        : activeLaunch.replyPreview
                      : `No final reply written (${stateLabel(activeLaunch.state)}). Inspect partial trace stream in center pane.`}
                  </pre>
                )}
                {traceMetaTab === "meta" && (
                  <dl className="sv-meta-dl">
                    <div>
                      <dt>Launch ID</dt>
                      <dd className="code-mono">
                        {maskDisplay(activeLaunch.launchId, cameraSafe, "launch")}
                      </dd>
                    </div>
                    <div>
                      <dt>Provider Session</dt>
                      <dd className="code-mono">
                        {activeLaunch.providerSessionId
                          ? maskDisplay(activeLaunch.providerSessionId, cameraSafe, "session")
                          : "none emitted"}
                      </dd>
                    </div>
                    <div>
                      <dt>Model / State</dt>
                      <dd className="code-mono">
                        {activeLaunch.model || activeLaunch.provider} · {stateLabel(activeLaunch.state)}
                      </dd>
                    </div>
                    <div>
                      <dt>Events SHA-256</dt>
                      <dd className="code-mono">
                        {activeLaunch.eventsSha256
                          ? activeLaunch.eventsSha256.slice(0, 20)
                          : "n/a"}
                      </dd>
                    </div>
                    {activeLaunch.canonicalBilling && (
                      <div>
                        <dt>Deduped Cost</dt>
                        <dd className="num">
                          {fmtUsd(activeLaunch.canonicalBilling.costUsd, true)} (
                          {activeLaunch.canonicalBilling.costScope})
                        </dd>
                      </div>
                    )}
                    {activeLaunch.decisionCapture && (
                      <>
                        {activeLaunch.decisionCapture.decision_id && (
                          <div>
                            <dt>Decision ID</dt>
                            <dd className="code-mono">
                              {activeLaunch.decisionCapture.decision_id}
                            </dd>
                          </div>
                        )}
                        {activeLaunch.decisionCapture.contract?.wrapper_sha256 && (
                          <div>
                            <dt>Wrapper SHA-256</dt>
                            <dd className="code-mono">
                              {activeLaunch.decisionCapture.contract.wrapper_sha256.slice(0, 20)}
                            </dd>
                          </div>
                        )}
                        {activeLaunch.decisionCapture.served?.prompt_sha256 && (
                          <div>
                            <dt>Prompt SHA-256</dt>
                            <dd className="code-mono">
                              {activeLaunch.decisionCapture.served.prompt_sha256.slice(0, 20)}
                            </dd>
                          </div>
                        )}
                        {Array.isArray(activeLaunch.decisionCapture.served?.segments) && (
                          <div>
                            <dt>Prompt Segments</dt>
                            <dd className="code-mono">
                              {activeLaunch.decisionCapture.served.segments
                                .map((seg) => `${seg.kind}:${seg.byte_length}B`)
                                .join(" · ")}
                            </dd>
                          </div>
                        )}
                        {activeLaunch.decisionCapture.execution && (
                          <div>
                            <dt>Requested / Observed</dt>
                            <dd className="code-mono">
                              {activeLaunch.decisionCapture.execution.requested_model || "default"} (
                              {activeLaunch.decisionCapture.execution.requested_effort || "default"}) →{" "}
                              {activeLaunch.decisionCapture.execution.observed_model || activeLaunch.model || "unknown"}
                            </dd>
                          </div>
                        )}
                        {typeof activeLaunch.decisionCapture.actions?.tool_call_count === "number" && (
                          <div>
                            <dt>Captured Tools</dt>
                            <dd className="num">
                              {fmtNum(activeLaunch.decisionCapture.actions.tool_call_count)} calls
                            </dd>
                          </div>
                        )}
                      </>
                    )}
                  </dl>
                )}
              </div>
            ) : (
              <div className="sv-empty-quiet">Select a participant launch on the left.</div>
            )}
          </aside>
          )}
        </div>
      )}

      {/* Read-Only Inspect Proof Modal (proofMode: "inspect_only", proofExecutable: false) */}
      <AnimatePresence>
        {inspectedProof && (
          <motion.div
            className="tf-modal-backdrop"
            onClick={() => setInspectedProof(null)}
            role="dialog"
            aria-modal="true"
            aria-label="Inspect finding proof"
            initial={{ opacity: 0 }}
            animate={{ opacity: 1 }}
            exit={{ opacity: 0 }}
            transition={{ duration: 0.16 }}
          >
            <motion.div
              className="tf-modal-sheet sv-modal"
              onClick={(e) => e.stopPropagation()}
              initial={{ opacity: 0, transform: "scale(0.96) translateY(8px)" }}
              animate={{ opacity: 1, transform: "scale(1) translateY(0px)" }}
              exit={{ opacity: 0, transform: "scale(0.96) translateY(8px)" }}
              transition={{ duration: 0.18, ease: [0.23, 1, 0.32, 1] }}
            >
              <div className="tf-modal-head">
                <div className="sv-phead-left">
                  <ShieldAlert size={16} strokeWidth={1.8} style={{ color: "var(--tf-brass)" }} />
                  <span className="sheet-heading">Inspect proof</span>
                  <span className="sv-quiet-chip is-jade">Inspect Only · Never Executed</span>
                </div>
                <button
                  type="button"
                  className="tf-icon-btn sm"
                  onClick={() => setInspectedProof(null)}
                  aria-label="Close proof modal"
                >
                  <X size={15} />
                </button>
              </div>

              <div className="tf-modal-body">
                <div className="sv-proof-meta">
                  <div>
                    <span className="sv-meta-k">Severity / State</span>
                    <span className="sv-meta-v">
                      {inspectedProof.severity || "NOTE"} · {stateLabel(inspectedProof.state)}
                    </span>
                  </div>
                  <div>
                    <span className="sv-meta-k">Reporter / Fixer</span>
                    <span className="sv-meta-v">
                      {inspectedProof.reporter || "unknown"}
                      {inspectedProof.fixer ? ` -> ${inspectedProof.fixer}` : ""}
                    </span>
                  </div>
                  <div>
                    <span className="sv-meta-k">Round / Commit</span>
                    <span className="sv-meta-v code-mono">
                      {inspectedProof.round != null ? `Round ${inspectedProof.round}` : "n/a"}
                      {inspectedProof.commitSha ? ` · ${inspectedProof.commitSha.slice(0, 12)}` : ""}
                    </span>
                  </div>
                  <div>
                    <span className="sv-meta-k">Location</span>
                    <span className="sv-meta-v code-mono">
                      {maskDisplay(inspectedProof.location || inspectedProof.key, cameraSafe, "path")}
                    </span>
                  </div>
                </div>

                <div className="sv-proof-block">
                  <span className="sv-meta-k">Finding</span>
                  <pre className="sv-side-pre">
                    {cameraSafe
                      ? `[Camera Safe active: ${fmtNum(inspectedProof.body.length)} chars]`
                      : inspectedProof.body}
                  </pre>
                </div>

                <div className="sv-proof-block">
                  <div className="sv-phead-bare">
                    <span className="sv-meta-k">Stored Proof Command (Read-Only)</span>
                    {inspectedProof.proof && (
                      <Tip title="Copy proof command" detail="Copy string without running it">
                        <button
                          type="button"
                          className="sv-mini-ic-btn"
                          onClick={() => handleCopyProof(inspectedProof)}
                        >
                          <Copy size={12.5} />
                          <span>{copiedProofId === String(inspectedProof.id) ? "Copied" : "Copy"}</span>
                        </button>
                      </Tip>
                    )}
                  </div>
                  {inspectedProof.proofCwd && (
                    <div className="code-mono sv-proof-cwd">
                      cwd: {maskDisplay(inspectedProof.proofCwd, cameraSafe, "cwd")}
                    </div>
                  )}
                  <pre className="sv-raw-pre code-mono">
                    {inspectedProof.proof || "(no proof command recorded)"}
                  </pre>
                </div>

                {inspectedProof.checkOutput && (
                  <div className="sv-proof-block">
                    <span className="sv-meta-k">Recorded Check Output</span>
                    <pre className="sv-raw-pre code-mono">
                      {cameraSafe
                        ? `[Camera Safe active: ${fmtNum(inspectedProof.checkOutput.length)} chars]`
                        : inspectedProof.checkOutput}
                    </pre>
                  </div>
                )}

                <div className="sv-proof-safety">
                  <Lock size={13} />
                  <span>
                    Proof inspection is read-only (proofMode: inspect_only, proofExecutable: false). TF
                    Insights never executes stored proof commands automatically.
                  </span>
                </div>
              </div>
            </motion.div>
          </motion.div>
        )}
      </AnimatePresence>
    </div>
  );
};
