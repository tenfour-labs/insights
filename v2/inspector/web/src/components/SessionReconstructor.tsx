import React, { useEffect, useMemo, useRef, useState } from "react";
import { ArrowLeft, CheckSquare, ChevronDown, ChevronRight, Cpu, Eye, GitBranch, Layers, Square } from "lucide-react";
import { fetchEventDetail } from "../api";
import { getProductBrand } from "../brandAssets";
import type { NotePatchPayload, ReconstructedEvent, SessionReconstructResponse } from "../types";
import { InlineAuthorSwitch } from "./AuthorControl";
import { AtelierIcon, ProductMascot } from "./MotionIcons";
import { ProcessingDiff } from "./ProcessingDiff";
import { fmtNum, fmtTs, MiniGlyph, OverlayStamps, RoleKindIcon } from "./Stamps";
import { Tip } from "./Tooltip";

interface Props {
  data: SessionReconstructResponse | null;
  loading: boolean;
  error: string | null;
  highlightSeq: number | null;
  onBack: () => void;
  onSwitchSession: (product: string, sessionId: string, focusSeq?: number) => void;
  onLoadSlice: (offset: number) => void;
  onInspectEvent: (eventId: string) => void;
  onQuickPatch: (patch: NotePatchPayload, toastLabel: string) => void;
  selectedIds: Set<string>;
  onToggleSelectItem: (id: string, idx: number, shiftKey: boolean) => void;
  onSelectSessionUserTurns: (ids: string[]) => void;
  showLabels: boolean;
}

type ReelChunk =
  | { type: "event"; ev: ReconstructedEvent }
  | { type: "burst"; id: string; events: ReconstructedEvent[] };

type TraceBucket = "thinking" | "tool" | "system" | "meta" | "user" | "agent";

function classifyEventBucket(ev: {
  role: string;
  kind: string;
  decision?: unknown;
}): TraceBucket {
  if (ev.kind === "thinking") return "thinking";
  if (ev.kind === "tool_call" || ev.kind === "tool_result" || ev.role === "tool") return "tool";
  if (
    ev.role === "system" ||
    ev.role === "developer" ||
    ev.kind === "system_prompt" ||
    ev.kind === "context_injection" ||
    ev.kind === "compaction_summary"
  ) {
    return "system";
  }
  if (ev.role === "meta" || ev.kind === "meta") return "meta";
  if (ev.role === "user" || Boolean(ev.decision)) return "user";
  return "agent";
}

function isToolOrMeta(ev: ReconstructedEvent): boolean {
  const b = classifyEventBucket(ev);
  return b === "tool" || b === "meta";
}

export const SessionReconstructor: React.FC<Props> = ({
  data,
  loading,
  error,
  highlightSeq,
  onBack,
  onSwitchSession,
  onLoadSlice,
  onInspectEvent,
  onQuickPatch,
  selectedIds,
  onToggleSelectItem,
  onSelectSessionUserTurns,
  showLabels,
}) => {
  const [showUser, setShowUser] = useState(true);
  const [showModel, setShowModel] = useState(true);
  const [showThinking, setShowThinking] = useState(true);
  const [showTools, setShowTools] = useState(true);
  const [showSystem, setShowSystem] = useState(true);
  const [showMeta, setShowMeta] = useState(true);
  const [showOffPath, setShowOffPath] = useState(true);
  const [groupBursts, setGroupBursts] = useState(false);
  const [showDiffs, setShowDiffs] = useState(true);
  const [localSearch, setLocalSearch] = useState("");
  const [jumpSeqInput, setJumpSeqInput] = useState("");
  const [expandedBursts, setExpandedBursts] = useState<Record<string, boolean>>({});
  const reelRef = useRef<HTMLDivElement | null>(null);

  useEffect(() => {
    if (highlightSeq == null || !data) return;
    const el = document.getElementById(`seq-${highlightSeq}`);
    if (el) {
      el.scrollIntoView({ behavior: "instant", block: "start" });
    }
  }, [highlightSeq, data]);

  const bucketCounts = useMemo(() => {
    const counts = {
      user: 0,
      agent: 0,
      thinking: 0,
      tool: 0,
      system: 0,
      meta: 0,
      offPath: 0,
    };
    if (!data) return counts;
    for (const tk of data.minimap) {
      const b = classifyEventBucket({ role: tk.role, kind: tk.kind });
      counts[b] += 1;
      if (!tk.onMainPath) counts.offPath += 1;
    }
    return counts;
  }, [data]);

  const filteredEvents = useMemo(() => {
    if (!data) return [];
    const ql = localSearch.trim().toLowerCase();
    return data.events.filter((ev) => {
      if (!showOffPath && !ev.onMainPath) return false;
      const bucket = classifyEventBucket(ev);
      if (bucket === "meta" && !showMeta) return false;
      if (bucket === "system" && !showSystem) return false;
      if (bucket === "tool" && !showTools) return false;
      if (bucket === "thinking" && !showThinking) return false;
      if (bucket === "user" && !showUser) return false;
      if (bucket === "agent" && !showModel) return false;

      if (ql) {
        const blob = [
          ev.text,
          ev.decision?.textTyped || "",
          ev.decision?.rule || "",
          ev.decision?.signal || "",
          ev.model,
          ev.role,
          ev.kind,
          ev.contentJson ? JSON.stringify(ev.contentJson).slice(0, 4000) : "",
        ]
          .join("\n")
          .toLowerCase();
        if (!blob.includes(ql)) return false;
      }
      return true;
    });
  }, [
    data,
    showUser,
    showModel,
    showThinking,
    showTools,
    showSystem,
    showMeta,
    showOffPath,
    localSearch,
  ]);

  const chunks: ReelChunk[] = useMemo(() => {
    if (!groupBursts) {
      return filteredEvents.map((ev) => ({ type: "event", ev }));
    }
    const out: ReelChunk[] = [];
    let buf: ReconstructedEvent[] = [];
    const flush = () => {
      if (!buf.length) return;
      if (buf.length >= 3) {
        out.push({ type: "burst", id: `b-${buf[0].seq}-${buf[buf.length - 1].seq}`, events: buf });
      } else {
        buf.forEach((ev) => out.push({ type: "event", ev }));
      }
      buf = [];
    };
    for (const ev of filteredEvents) {
      const keepVisible =
        ev.hasSecret ||
        ev.labels.length > 0 ||
        Boolean(ev.note) ||
        ev.seq === highlightSeq;
      if (isToolOrMeta(ev) && !keepVisible) {
        buf.push(ev);
      } else {
        flush();
        out.push({ type: "event", ev });
      }
    }
    flush();
    return out;
  }, [filteredEvents, groupBursts, highlightSeq]);

  const jumpToSeq = (seq: number) => {
    if (!data) return;
    const tick = data.minimap.find((m) => m.seq >= seq);
    if (!tick) return;
    const inLoadedRange = tick.idx >= data.offset && tick.idx < data.offset + data.events.length;
    if (!inLoadedRange) {
      const targetOffset = Math.max(0, Math.floor(tick.idx / data.limit) * data.limit);
      onLoadSlice(targetOffset);
      return;
    }
    const el = document.getElementById(`seq-${tick.seq}`);
    if (el) {
      el.scrollIntoView({ behavior: "instant", block: "start" });
    }
  };

  if (loading && !data) {
    return (
      <div className="main-pane">
        <div className="empty-state">
          <div className="empty-title">Reconstructing sequential timeline…</div>
        </div>
      </div>
    );
  }

  if (error) {
    return (
      <div className="main-pane">
        <div className="error-banner">{error}</div>
      </div>
    );
  }

  if (!data) {
    return (
      <div className="main-pane">
        <div className="empty-state">
          <div className="empty-title">No session selected</div>
          <div className="empty-sub">Select any session or prompt to replay its full timeline.</div>
        </div>
      </div>
    );
  }

  const s = data.session;
  const brand = getProductBrand(s.product);
  const maxTicks = 160;
  const minimapStep = Math.max(1, Math.ceil(data.minimap.length / maxTicks));
  const minimapSample = data.minimap.filter((_, i) => i % minimapStep === 0);

  return (
    <div
      className="session-shell"
      style={{ "--card-rgb": brand.accentRgb } as React.CSSProperties}
    >
      <div className={`session-header ${brand.cardClass}`}>
        <div className="session-header-top">
          <div style={{ display: "flex", alignItems: "flex-start", gap: 12, minWidth: 0 }}>
            <Tip title="Back to list">
              <button
                type="button"
                className="tf-icon-btn"
                onClick={onBack}
                aria-label="Back to list"
              >
                <ArrowLeft size={15} />
              </button>
            </Tip>
            <div style={{ minWidth: 0 }}>
              <div className="session-head-eyebrow">
                <ProductMascot
                  product={s.product}
                  snapshot={s.snapshot}
                  host={s.host}
                  client={s.client}
                  size={38}
                  showLabels={showLabels}
                />
                <span className="num muted">{fmtNum(s.eventsCount)} events</span>
                <span className="num muted">· {fmtNum(s.darrellPrompts)} prompts by me</span>
              </div>
              <h1 className="session-title">{s.title || s.sessionId}</h1>
              <div className="session-meta-strip">
                <span className="num">
                  {fmtTs(s.firstTs)} &rarr; {fmtTs(s.lastTs)}
                </span>
                {s.cwd && <span>· {s.cwd}</span>}
              </div>
            </div>
          </div>

          <div className="tf-icon-cluster">
            {s.models.length > 0 && (
              <MiniGlyph
                title={`Models (${s.models.length})`}
                detail={s.models.join(", ")}
                count={s.models.length > 1 ? s.models.length : undefined}
                accentRgb={brand.accentRgb}
              >
                <Cpu size={14} strokeWidth={1.65} />
              </MiniGlyph>
            )}
            {s.summary.secrets > 0 && (
              <AtelierIcon
                icon="secretKey"
                title={`${s.summary.secrets} Secret Flags`}
                count={s.summary.secrets}
                size={21}
              />
            )}
            {s.summary.pii > 0 && (
              <AtelierIcon
                icon="piiShield"
                title={`${s.summary.pii} PII Flagged`}
                count={s.summary.pii}
                size={21}
              />
            )}
            {s.summary.labels > 0 && (
              <AtelierIcon
                icon="externalTag"
                title={`${s.summary.labels} External Labels`}
                count={s.summary.labels}
                size={21}
              />
            )}
            {s.summary.benchmark > 0 && (
              <AtelierIcon
                icon="benchmarkFlask"
                title={`${s.summary.benchmark} BenchmarkV1 Rows`}
                count={s.summary.benchmark}
                size={21}
              />
            )}
          </div>
        </div>
      </div>

      {/* Parent / Child Subagent Tree */}
      {data.tree.length > 1 && (
        <div className="session-tree-bar" aria-label="Subagent session tree">
          <GitBranch size={15} strokeWidth={1.65} style={{ flexShrink: 0 }} />
          {data.tree.map((node) => (
            <Tip
              key={node.sessionId}
              title={node.title || node.sessionId}
              detail={`${fmtNum(node.events)} events · ${fmtNum(node.darrellPrompts)} prompts by me`}
            >
              <button
                type="button"
                className={`tree-node-btn ${node.isCurrent ? "current" : ""}`}
                onClick={() => onSwitchSession(s.product, node.sessionId)}
              >
                {node.depth > 0 && <span className="muted">{"↳".repeat(node.depth)}</span>}
                <span>{(node.title || node.sessionId).slice(0, 30)}</span>
                <span className="num muted">{fmtNum(node.events)}</span>
              </button>
            </Tip>
          ))}
        </div>
      )}

      {/* Organic Timeline Minimap */}
      <div className="minimap-bar">
        <span className="num muted" style={{ fontSize: 12 }}>
          {fmtNum(data.offset + 1)}–{fmtNum(data.offset + data.events.length)} / {fmtNum(data.totalEvents)}
        </span>
        <div className="minimap-strip">
          {minimapSample.map((tk) => {
            const cls = tk.hasSecret
              ? "t-secret"
              : tk.hasLabel
              ? "t-label"
              : tk.role === "user"
              ? "t-user"
              : tk.kind === "thinking"
              ? "t-think"
              : tk.role === "assistant" && tk.kind === "message"
              ? "t-model"
              : "t-tool";
            return (
              <Tip
                key={tk.eventId}
                title={`#${tk.seq} · ${tk.role}/${tk.kind}`}
                detail={tk.author ? `Author: ${tk.author}` : undefined}
              >
                <button
                  type="button"
                  className={`minimap-tick ${cls}`}
                  onClick={() => jumpToSeq(tk.seq)}
                  aria-label={`Jump to seq ${tk.seq}`}
                />
              </Tip>
            );
          })}
        </div>
        {data.totalEvents > data.limit && (
          <div className="pager">
            <button
              type="button"
              className="tf-btn-porcelain sm"
              disabled={data.offset <= 0}
              onClick={() => onLoadSlice(Math.max(0, data.offset - data.limit))}
            >
              Prev
            </button>
            <button
              type="button"
              className="tf-btn-porcelain sm"
              disabled={data.offset + data.limit >= data.totalEvents}
              onClick={() => onLoadSlice(data.offset + data.limit)}
            >
              Next
            </button>
          </div>
        )}
      </div>

      {/* Calm Layer Visibility Pills */}
      <div className="session-controls">
        <div className="toggle-group">
          <button
            type="button"
            className={`toggle-pill ${showUser ? "on" : ""}`}
            onClick={() => setShowUser((v) => !v)}
          >
            <span className="sr-unit-dot is-prompt" /> User <span className="num">{fmtNum(bucketCounts.user)}</span>
          </button>
          <button
            type="button"
            className={`toggle-pill ${showModel ? "on" : ""}`}
            onClick={() => setShowModel((v) => !v)}
          >
            <span className="sr-unit-dot is-reply" /> Agent <span className="num">{fmtNum(bucketCounts.agent)}</span>
          </button>
          <button
            type="button"
            className={`toggle-pill ${showThinking ? "on" : ""}`}
            onClick={() => setShowThinking((v) => !v)}
          >
            <span className="sr-unit-dot is-thinking" /> Thinking <span className="num">{fmtNum(bucketCounts.thinking)}</span>
          </button>
          <button
            type="button"
            className={`toggle-pill ${showTools ? "on" : ""}`}
            onClick={() => setShowTools((v) => !v)}
          >
            <span className="sr-unit-dot is-tool-call" /> Tools <span className="num">{fmtNum(bucketCounts.tool)}</span>
          </button>
          <button
            type="button"
            className={`toggle-pill ${showSystem ? "on" : ""}`}
            onClick={() => setShowSystem((v) => !v)}
          >
            <span className="sr-unit-dot is-system" /> System <span className="num">{fmtNum(bucketCounts.system)}</span>
          </button>
          <button
            type="button"
            className={`toggle-pill ${showMeta ? "on" : ""}`}
            onClick={() => setShowMeta((v) => !v)}
          >
            <span className="sr-unit-dot is-meta" /> Meta <span className="num">{fmtNum(bucketCounts.meta)}</span>
          </button>
          <button
            type="button"
            className={`toggle-pill ${showOffPath ? "on" : ""}`}
            onClick={() => setShowOffPath((v) => !v)}
          >
            Off-branch <span className="num">{fmtNum(bucketCounts.offPath)}</span>
          </button>
          <button
            type="button"
            className={`toggle-pill ${groupBursts ? "on" : ""}`}
            onClick={() => setGroupBursts((v) => !v)}
          >
            <Layers size={12} /> Group tools
          </button>
          <button
            type="button"
            className={`toggle-pill ${showDiffs ? "on" : ""}`}
            onClick={() => setShowDiffs((v) => !v)}
          >
            Diffs
          </button>
          {(() => {
            const userTurnIds = filteredEvents
              .filter((e) => e.role === "user" || Boolean(e.decision))
              .map((e) => e.eventId);
            if (!userTurnIds.length) return null;
            const allChecked = userTurnIds.every((id) => selectedIds.has(id));
            return (
              <button
                type="button"
                className={`toggle-pill ${allChecked ? "on" : ""}`}
                onClick={() => onSelectSessionUserTurns(allChecked ? [] : userTurnIds)}
              >
                <CheckSquare size={12} /> {allChecked ? "Unselect" : "Select"}{" "}
                <span className="num">{userTurnIds.length}</span> user turns
              </button>
            );
          })()}
        </div>

        <div style={{ display: "flex", alignItems: "center", gap: 6 }}>
          <input
            type="text"
            className="rail-input"
            style={{ width: 164, height: 30 }}
            placeholder="Filter turns..."
            value={localSearch}
            onChange={(e) => setLocalSearch(e.target.value)}
          />
          <form
            onSubmit={(e) => {
              e.preventDefault();
              const n = parseInt(jumpSeqInput, 10);
              if (!Number.isNaN(n)) jumpToSeq(n);
            }}
          >
            <input
              type="number"
              className="rail-input num"
              style={{ width: 76, height: 30 }}
              placeholder="#seq"
              value={jumpSeqInput}
              onChange={(e) => setJumpSeqInput(e.target.value)}
            />
          </form>
        </div>
      </div>

      {/* Sequential Turn Stream */}
      <div className="reel-scroll" ref={reelRef}>
        <div className="reel-inner">
          {chunks.map((chunk) => {
            if (chunk.type === "burst") {
              const open = Boolean(expandedBursts[chunk.id]);
              return (
                <div key={chunk.id} className="burst-row">
                  <button
                    type="button"
                    className="burst-btn"
                    onClick={() =>
                      setExpandedBursts((prev) => ({ ...prev, [chunk.id]: !prev[chunk.id] }))
                    }
                  >
                    <span style={{ display: "inline-flex", alignItems: "center", gap: 8 }}>
                      {open ? <ChevronDown size={14} /> : <ChevronRight size={14} />}
                      <span>
                        <span className="num">{chunk.events.length}</span> tool steps ·{" "}
                        <span className="num">
                          #{chunk.events[0].seq}–#{chunk.events[chunk.events.length - 1].seq}
                        </span>
                      </span>
                    </span>
                    <span className="muted">{open ? "collapse" : "expand"}</span>
                  </button>
                  {open && (
                    <div className="burst-children">
                      {chunk.events.map((ev) => (
                        <TurnCard
                          key={ev.eventId}
                          ev={ev}
                          turnIdx={filteredEvents.indexOf(ev)}
                          brandClass={brand.cardClass}
                          highlighted={ev.seq === highlightSeq}
                          isSelected={selectedIds.has(ev.eventId)}
                          showDiffs={showDiffs}
                          showLabels={showLabels}
                          onInspect={() => onInspectEvent(ev.eventId)}
                          onQuickPatch={onQuickPatch}
                          onToggleSelect={onToggleSelectItem}
                        />
                      ))}
                    </div>
                  )}
                </div>
              );
            }
            return (
              <TurnCard
                key={chunk.ev.eventId}
                ev={chunk.ev}
                turnIdx={filteredEvents.indexOf(chunk.ev)}
                brandClass={brand.cardClass}
                highlighted={chunk.ev.seq === highlightSeq}
                isSelected={selectedIds.has(chunk.ev.eventId)}
                showDiffs={showDiffs}
                showLabels={showLabels}
                onInspect={() => onInspectEvent(chunk.ev.eventId)}
                onQuickPatch={onQuickPatch}
                onToggleSelect={onToggleSelectItem}
              />
            );
          })}

          {chunks.length === 0 && (
            <div className="empty-state">
              <div className="empty-title">No visible turns</div>
              <div className="empty-sub">Enable Tools, System, or Meta pills above.</div>
            </div>
          )}
        </div>
      </div>
    </div>
  );
};

const TurnCard: React.FC<{
  ev: ReconstructedEvent;
  turnIdx: number;
  brandClass: string;
  highlighted: boolean;
  isSelected: boolean;
  showDiffs: boolean;
  showLabels: boolean;
  onInspect: () => void;
  onQuickPatch: (patch: NotePatchPayload, toastLabel: string) => void;
  onToggleSelect: (id: string, idx: number, shiftKey: boolean) => void;
}> = ({
  ev,
  turnIdx,
  brandClass: _brandClass,
  highlighted,
  isSelected,
  showDiffs,
  showLabels,
  onInspect,
  onQuickPatch,
  onToggleSelect,
}) => {
  const [fullPayload, setFullPayload] = useState<{
    text: string;
    contentJson: unknown;
  } | null>(null);
  const [loadingFull, setLoadingFull] = useState(false);

  const effectiveAuthor = ev.note?.authorOverride || ev.decision?.author || "";
  const bucket = classifyEventBucket(ev);
  const isUserSlot = ev.role === "user" || Boolean(ev.decision);
  const isThink = bucket === "thinking";
  const isTool = bucket === "tool";
  const isToolCall = ev.kind === "tool_call";
  const isSystem = bucket === "system";
  const isMeta = bucket === "meta";
  const unitClass =
    bucket === "user"
      ? "is-unit-prompt"
      : isThink
      ? "is-unit-thinking"
      : isTool
      ? isToolCall
        ? "is-unit-tool-call"
        : "is-unit-tool-result"
      : isSystem
      ? "is-unit-system"
      : isMeta
      ? "is-unit-meta"
      : "is-unit-reply";

  const cardClass = [
    "turn-card",
    unitClass,
    isThink
      ? "is-thinking"
      : isTool
      ? "is-tool"
      : isSystem
      ? "is-system"
      : isMeta
      ? "is-meta"
      : bucket === "agent"
      ? "is-agent"
      : "is-prompt",
    !ev.onMainPath ? "is-offpath" : "",
    highlighted ? "highlighted" : "",
    isSelected ? "is-selected" : "",
  ]
    .filter(Boolean)
    .join(" ");

  const displayRole =
    isSystem
      ? ev.kind === "system_prompt"
        ? "System Prompt"
        : ev.kind === "context_injection"
        ? "Context Injection"
        : ev.kind === "compaction_summary"
        ? "Compaction Summary"
        : `System / ${ev.kind}`
      : isMeta
      ? `Meta / ${ev.kind}`
      : effectiveAuthor === "darrell"
      ? "Me"
      : effectiveAuthor === "notDarrell"
      ? "Not Me (Agent)"
      : effectiveAuthor === "unsure"
      ? "Unsure"
      : ev.role === "assistant"
      ? ev.kind === "thinking"
        ? "Reasoning"
        : ev.kind === "tool_call"
        ? "Tool Call"
        : "Agent Reply"
      : ev.kind === "tool_result"
      ? "Tool Result"
      : `${ev.role} / ${ev.kind}`;

  const rawText = fullPayload ? fullPayload.text : ev.text || "";
  const activeContentJson = fullPayload ? fullPayload.contentJson : ev.contentJson;

  // Never hide raw spans: show complete raw event text first (falling back to decision text or raw JSON).
  let primaryText = rawText || ev.decision?.textTyped || "";
  let isStructuredPrimary = false;
  let providerOpaqueNote = "";

  if (!primaryText && activeContentJson != null) {
    isStructuredPrimary = true;
    if (
      ev.kind === "thinking" &&
      typeof activeContentJson === "object" &&
      activeContentJson !== null
    ) {
      const cj = activeContentJson as Record<string, unknown>;
      if (
        (typeof cj.signature === "string" || typeof cj.encrypted_content === "string") &&
        !cj.thinking
      ) {
        providerOpaqueNote =
          "Provider stored signed/encrypted reasoning block without plaintext; full stored JSON shown below";
      }
    }
    primaryText =
      typeof activeContentJson === "string"
        ? activeContentJson
        : JSON.stringify(activeContentJson, null, 2);
  }
  if (!primaryText) {
    primaryText = "(empty stored record)";
  }

  const showSecondaryJson =
    !isStructuredPrimary &&
    activeContentJson != null &&
    (isSystem || isMeta || (isThink && typeof activeContentJson === "object"));

  const isTruncated = !fullPayload && Boolean(ev.textTruncated || ev.contentTruncated);

  const handleLoadFullInline = async () => {
    setLoadingFull(true);
    try {
      const detail = await fetchEventDetail(ev.eventId);
      setFullPayload({
        text: detail.event.text || "",
        contentJson: detail.event.contentJson,
      });
    } finally {
      setLoadingFull(false);
    }
  };

  return (
    <article id={`seq-${ev.seq}`} className={cardClass}>
      <div className="turn-head">
        <div className="turn-head-left">
          {isUserSlot && (
            <button
              type="button"
              className={`card-select-btn ${isSelected ? "is-checked" : ""}`}
              onClick={(e) => {
                e.stopPropagation();
                onToggleSelect(ev.eventId, turnIdx, e.shiftKey);
              }}
              aria-pressed={isSelected}
              aria-label="Select turn for batch action"
              title="Select for batch (Shift+Click for range)"
            >
              {isSelected ? (
                <CheckSquare size={14} strokeWidth={2} />
              ) : (
                <Square size={14} strokeWidth={1.7} />
              )}
            </button>
          )}
          <span className="seq-badge num">#{ev.seq}</span>
          <RoleKindIcon role={ev.role} kind={ev.kind} model={ev.model} />
          <span className="turn-role">{displayRole}</span>
          {ev.model && <span className="turn-model">{ev.model}</span>}
          <span className="turn-ts num">{fmtTs(ev.tsUtc)}</span>
          <OverlayStamps
            author={ev.decision?.author}
            signal={ev.decision?.signal}
            modality={ev.decision?.modality}
            via={ev.decision?.via}
            rule={ev.decision?.rule}
            isCanonical={ev.isCanonical}
            onMainPath={ev.onMainPath}
            hasSecret={ev.hasSecret || ev.contextHasSecret}
            secretKind={ev.secretKind}
            piiKinds={ev.piiKinds}
            labels={ev.labels}
            benchmark={ev.benchmark}
            note={ev.note}
            removedSpansCount={ev.decision?.removedSpans?.length || 0}
            pastedChars={ev.decision?.pastedChars || 0}
            copyOf={ev.decision?.copyOf}
            showLabels={showLabels}
          />
        </div>

        <div className="turn-head-right">
          {isUserSlot && (
            <InlineAuthorSwitch
              eventId={ev.eventId}
              pipelineAuthor={ev.decision?.author}
              pipelineRule={ev.decision?.rule}
              note={ev.note}
              onPatch={onQuickPatch}
              showLabels={showLabels}
            />
          )}
          <Tip title="Inspect Specimen">
            <button
              type="button"
              className="tf-icon-btn sm"
              onClick={onInspect}
              aria-label="Inspect event"
            >
              <Eye size={14} strokeWidth={1.7} />
            </button>
          </Tip>
        </div>
      </div>

      <div className="turn-body">
        {providerOpaqueNote && <div className="trace-meta-note">{providerOpaqueNote}</div>}
        <pre
          className={`turn-prose ${
            isTool || isThink || isMeta || isStructuredPrimary ? "code-prose" : ""
          }`}
        >
          {primaryText}
        </pre>

        {showSecondaryJson && (
          <div className="turn-raw-json-wrap">
            <div className="turn-raw-json-title">
              Stored payload JSON{" "}
              <span className="num">({fmtNum(ev.contentBytes)} bytes)</span>
            </div>
            <pre className="turn-prose code-prose turn-raw-json-pre">
              {typeof activeContentJson === "string"
                ? activeContentJson
                : JSON.stringify(activeContentJson, null, 2)}
            </pre>
          </div>
        )}

        {isTruncated && (
          <div className="turn-trunc-note">
            Showing first 250,000 chars of{" "}
            <span className="num">{fmtNum(Math.max(ev.textChars, ev.contentBytes))}</span> bytes.{" "}
            <button
              type="button"
              className="text-link-btn"
              disabled={loadingFull}
              onClick={handleLoadFullInline}
            >
              {loadingFull ? "Loading full trace..." : "Load full untruncated trace inline"}
            </button>
            {" · "}
            <button type="button" className="text-link-btn" onClick={onInspect}>
              Open in Specimen Drawer
            </button>
          </div>
        )}

        {showDiffs && ev.decision && (
          <ProcessingDiff
            textRaw={rawText}
            textTyped={ev.decision.textTyped}
            pastedText={ev.decision.pastedText}
            removedSpans={ev.decision.removedSpans}
          />
        )}

        {ev.labels.length > 0 && (
          <div className="label-banner">
            {ev.labels.map((l, i) => (
              <div key={i}>
                <strong>
                  {l.dataset} · {l.labeler}: {l.label}
                  {l.does ? ` (${l.does})` : ""}
                </strong>
                {l.why ? ` · ${l.why}` : ""}
              </div>
            ))}
          </div>
        )}
      </div>
    </article>
  );
};
