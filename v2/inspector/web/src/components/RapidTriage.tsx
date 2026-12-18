import React, { useEffect, useState } from "react";
import {
  Bot,
  Bug,
  CheckSquare,
  ChevronLeft,
  ChevronRight,
  Eye,
  FlaskConical,
  HelpCircle,
  Play,
  Sparkles,
  Square,
  Undo2,
  UserCheck,
  X,
  Zap,
} from "lucide-react";
import { fetchEventDetail } from "../api";
import { getProductBrand } from "../brandAssets";
import type {
  AuthorOverride,
  CurationStatus,
  EventDetailResponse,
  MessageRow,
  NotePatchPayload,
  RawEventRow,
} from "../types";
import { ProductMascot } from "./MotionIcons";
import { ProcessingDiff } from "./ProcessingDiff";
import { compactDate, compactTime, fmtNum, OverlayStamps } from "./Stamps";

interface Props {
  mode: "messages" | "events";
  messages: MessageRow[];
  events: RawEventRow[];
  index: number;
  offset: number;
  total: number;
  loading: boolean;
  autoAdvance: boolean;
  onToggleAutoAdvance: () => void;
  selectedIds: Set<string>;
  onToggleSelect: (id: string) => void;
  onPrev: () => void;
  onNext: () => void;
  onPatchAndAdvance: (patch: NotePatchPayload, toastLabel: string, shouldAdvance: boolean) => void;
  onOpenSession: (product: string, sessionId: string, seq: number) => void;
  onInspectEvent: (eventId: string) => void;
  onUndo: () => void;
  canUndo: boolean;
  onExit: () => void;
  showLabels: boolean;
}

export const RapidTriage: React.FC<Props> = ({
  mode,
  messages,
  events,
  index,
  offset,
  total,
  loading,
  autoAdvance,
  onToggleAutoAdvance,
  selectedIds,
  onToggleSelect,
  onPrev,
  onNext,
  onPatchAndAdvance,
  onOpenSession,
  onInspectEvent,
  onUndo,
  canUndo,
  onExit,
  showLabels,
}) => {
  const m = mode === "messages" ? messages[index] : undefined;
  const ev = mode === "events" ? events[index] : undefined;
  const currentId = m ? m.id : ev ? ev.eventId : null;

  const [detail, setDetail] = useState<EventDetailResponse | null>(null);

  useEffect(() => {
    if (!currentId) {
      setDetail(null);
      return;
    }
    const ac = new AbortController();
    fetchEventDetail(currentId, ac.signal)
      .then((res) => setDetail(res))
      .catch(() => {});
    return () => ac.abort();
  }, [currentId]);

  const absPos = offset + index + 1;
  const pct = total > 0 ? Math.min(100, Math.max(0.5, (absPos / total) * 100)) : 0;

  if (!m && !ev) {
    return (
      <div className="triage-shell">
        <div className="triage-topbar">
          <div style={{ display: "flex", alignItems: "center", gap: 8 }}>
            <Zap size={15} strokeWidth={1.85} style={{ color: "var(--tf-red)" }} />
            <span style={{ fontWeight: 500 }}>Rapid Triage</span>
          </div>
          <button type="button" className="tf-btn-porcelain sm" onClick={onExit}>
            <X size={13} /> Exit
          </button>
        </div>
        <div className="empty-state">
          <div className="empty-title">{loading ? "Loading next page…" : "No matching records"}</div>
          <div className="empty-sub">Adjust filters or exit Rapid Triage to return to the list.</div>
        </div>
      </div>
    );
  }

  const product = m ? m.product : ev!.product;
  const sessionId = m ? m.sessionId : ev!.sessionId;
  const seq = m ? m.seq : ev!.seq;
  const tsUtc = m ? m.tsUtc : ev!.tsUtc;
  const snapshot = m ? m.snapshot : ev!.snapshot;
  const host = m ? m.host : ev!.host;
  const client = m ? m.client : ev!.client;
  const author = m ? m.author : ev!.author;
  const rule = m ? m.rule : ev!.rule;
  const note = m ? m.note : ev!.note;
  const brand = getProductBrand(product);

  const curAuthor: AuthorOverride = note?.authorOverride || "";
  const curSft: CurationStatus = note?.sftStatus || "";
  const curEval: CurationStatus = note?.evalStatus || "";
  const curBug = Boolean(note?.ruleBug);
  const isSelected = Boolean(currentId && selectedIds.has(currentId));

  const fullText =
    detail?.event.eventId === currentId
      ? detail.decision?.textTyped || detail.event.text || "(empty)"
      : m
      ? m.textTyped || m.textRaw || "(empty)"
      : ev!.textPreview || "(structured payload)";

  const replyText =
    detail?.event.eventId === currentId
      ? detail.humanMessage?.replyFinalText || ""
      : m?.replyPreview || "";

  const setAuthor = (target: AuthorOverride) => {
    if (!currentId) return;
    const next: AuthorOverride = curAuthor === target ? "" : target;
    const label =
      next === "darrell"
        ? "Marked as Me"
        : next === "notDarrell"
        ? "Marked as Not Me (Agent)"
        : next === "unsure"
        ? "Marked as Unsure"
        : "Reverted to pipeline author";
    onPatchAndAdvance(
      { targetType: "event", targetId: currentId, authorOverride: next, merge: true },
      label,
      Boolean(next) && autoAdvance
    );
  };

  const cycleCuration = (field: "sftStatus" | "evalStatus") => {
    if (!currentId) return;
    const cur = field === "sftStatus" ? curSft : curEval;
    const next: CurationStatus = cur === "" ? "include" : cur === "include" ? "exclude" : "";
    const tag = field === "sftStatus" ? "SFT" : "Eval";
    const label = next === "include" ? `${tag}: Keep` : next === "exclude" ? `${tag}: Drop` : `Cleared ${tag}`;
    onPatchAndAdvance(
      { targetType: "event", targetId: currentId, [field]: next, merge: true },
      label,
      false
    );
  };

  const toggleBug = () => {
    if (!currentId) return;
    const next = !curBug;
    onPatchAndAdvance(
      { targetType: "event", targetId: currentId, ruleBug: next, merge: true },
      next ? "Flagged classifier rule bug" : "Cleared rule bug flag",
      false
    );
  };

  return (
    <div className="triage-shell" role="region" aria-label="Rapid keyboard triage">
      <div className="triage-topbar">
        <div style={{ display: "flex", alignItems: "center", gap: 10 }}>
          <span
            style={{
              display: "inline-flex",
              alignItems: "center",
              gap: 6,
              fontWeight: 600,
              color: "var(--tf-red)",
            }}
          >
            <Zap size={15} strokeWidth={2} />
            Rapid Triage
          </span>
          <span className="num" style={{ fontSize: 13 }}>
            {fmtNum(absPos)} / {fmtNum(total)}
          </span>
          <div className="triage-progress-track" aria-hidden="true">
            <div className="triage-progress-fill" style={{ width: `${pct}%` }} />
          </div>
        </div>

        <div style={{ display: "flex", alignItems: "center", gap: 7, flexWrap: "wrap" }}>
          <button
            type="button"
            className={`toggle-pill ${autoAdvance ? "on" : ""}`}
            onClick={onToggleAutoAdvance}
          >
            Auto-advance <kbd className="tf-kbd">A</kbd>
          </button>

          {canUndo && (
            <button type="button" className="tf-btn-porcelain sm" onClick={onUndo}>
              <Undo2 size={13} /> Undo <kbd className="tf-kbd">Z</kbd>
            </button>
          )}

          <div className="pager">
            <button
              type="button"
              className="tf-icon-btn sm"
              disabled={offset === 0 && index === 0}
              onClick={onPrev}
              aria-label="Previous item"
            >
              <ChevronLeft size={14} />
            </button>
            <button
              type="button"
              className="tf-icon-btn sm"
              disabled={absPos >= total}
              onClick={onNext}
              aria-label="Next item"
            >
              <ChevronRight size={14} />
            </button>
          </div>

          <button type="button" className="tf-btn-red sm" onClick={onExit}>
            <X size={13.5} /> Exit <kbd className="tf-kbd">Esc</kbd>
          </button>
        </div>
      </div>

      <div className="triage-stage">
        <article className={`triage-card ${brand.cardClass} ${isSelected ? "is-selected" : ""}`}>
          <div className="triage-card-head">
            <div style={{ display: "flex", alignItems: "center", flexWrap: "wrap", gap: 8 }}>
              <button
                type="button"
                className={`card-select-btn ${isSelected ? "is-checked" : ""}`}
                onClick={() => currentId && onToggleSelect(currentId)}
                aria-pressed={isSelected}
                aria-label="Select item for batch"
              >
                {isSelected ? <CheckSquare size={14} strokeWidth={2} /> : <Square size={14} strokeWidth={1.7} />}
              </button>

              <ProductMascot
                product={product}
                snapshot={snapshot}
                host={host}
                client={client}
                size={42}
                showLabels
              />

              <OverlayStamps
                author={author}
                signal={m ? m.signal : ev?.signal}
                modality={m ? m.modality : ev?.modality}
                via={m?.via}
                rule={rule}
                isCanonical={m?.isCanonical}
                onMainPath={m ? m.onMainPath : ev?.onMainPath}
                hasSecret={m ? m.hasSecret || m.contextHasSecret : Boolean(ev?.secretKind)}
                secretKind={ev?.secretKind}
                piiKinds={m?.piiKinds}
                labels={m ? m.labels : ev?.labels}
                benchmark={m ? m.benchmark : ev?.benchmark}
                note={note}
                removedSpansCount={m?.removedSpansCount}
                pastedChars={m?.pastedChars}
                attachmentsCount={m?.attachmentsCount}
                copyOf={m?.copyOf}
                showLabels={showLabels}
              />
            </div>

            <div style={{ display: "flex", alignItems: "center", gap: 8 }}>
              <span className="num muted" style={{ fontSize: 12 }}>
                #{seq} · {compactDate(tsUtc)} {compactTime(tsUtc)}
              </span>
              <button
                type="button"
                className="tf-icon-btn sm"
                onClick={() => currentId && onInspectEvent(currentId)}
                aria-label="Inspect full specimen"
                title="Inspect full specimen (O)"
              >
                <Eye size={14} strokeWidth={1.7} />
              </button>
              <button
                type="button"
                className="tf-hover-pill sm labels-on"
                onClick={() => onOpenSession(product, sessionId, seq)}
                aria-label="Open session reel"
                title="Open Thread (R)"
              >
                <Play size={13} strokeWidth={1.85} />
                <span className="tf-hover-label force-open">
                  <span className="tf-hover-label-inner">Open</span>
                </span>
              </button>
            </div>
          </div>

          <div style={{ display: "flex", alignItems: "center", flexWrap: "wrap", gap: 8, fontSize: 12 }} className="muted">
            {author && (
              <span>
                Pipeline: <strong style={{ color: "var(--card-ink)" }}>{author}</strong>
              </span>
            )}
            {rule && (
              <span>
                · Rule: <span className="code-mono">{rule}</span>
              </span>
            )}
            {m?.sessionTitle && <span>· {m.sessionTitle}</span>}
          </div>

          <pre className="triage-prompt">{fullText}</pre>

          {detail?.event.eventId === currentId && detail.decision && (
            <ProcessingDiff
              textRaw={detail.event.text}
              textTyped={detail.decision.textTyped}
              pastedText={detail.decision.pastedText}
              removedSpans={detail.decision.removedSpans}
            />
          )}

          {replyText && (
            <div className="triage-reply-box">
              <div className="triage-reply-label">
                Paired Agent Reply{m?.modelAfter ? ` · ${m.modelAfter}` : ""}
              </div>
              <pre className="triage-reply-text">{replyText}</pre>
            </div>
          )}

          <div className="triage-actions">
            <button
              type="button"
              className={`triage-btn ${curAuthor === "darrell" ? "is-active" : ""}`}
              onClick={() => setAuthor("darrell")}
            >
              <UserCheck size={15} strokeWidth={1.75} />
              <span>Me</span>
              <kbd className="tf-kbd">M</kbd>
            </button>

            <button
              type="button"
              className={`triage-btn ${curAuthor === "notDarrell" ? "is-red-active" : ""}`}
              onClick={() => setAuthor("notDarrell")}
            >
              <Bot size={15} strokeWidth={1.75} />
              <span>Not Me</span>
              <kbd className="tf-kbd">N</kbd>
            </button>

            <button
              type="button"
              className={`triage-btn ${curAuthor === "unsure" ? "is-active" : ""}`}
              onClick={() => setAuthor("unsure")}
            >
              <HelpCircle size={15} strokeWidth={1.75} />
              <span>Unsure</span>
              <kbd className="tf-kbd">U</kbd>
            </button>

            <button
              type="button"
              className={`triage-btn ${curBug ? "is-red-active" : ""}`}
              onClick={toggleBug}
            >
              <Bug size={15} strokeWidth={1.75} />
              <span>Rule Bug</span>
              <kbd className="tf-kbd">B</kbd>
            </button>

            <button
              type="button"
              className={`triage-btn ${curSft ? (curSft === "exclude" ? "is-red-active" : "is-active") : ""}`}
              onClick={() => cycleCuration("sftStatus")}
            >
              <Sparkles size={14.5} strokeWidth={1.75} />
              <span>
                SFT{curSft === "include" ? ": Keep" : curSft === "exclude" ? ": Drop" : ""}
              </span>
              <kbd className="tf-kbd">S</kbd>
            </button>

            <button
              type="button"
              className={`triage-btn ${curEval ? (curEval === "exclude" ? "is-red-active" : "is-active") : ""}`}
              onClick={() => cycleCuration("evalStatus")}
            >
              <FlaskConical size={14.5} strokeWidth={1.75} />
              <span>
                Eval{curEval === "include" ? ": Keep" : curEval === "exclude" ? ": Drop" : ""}
              </span>
              <kbd className="tf-kbd">E</kbd>
            </button>
          </div>
        </article>
      </div>

      <div className="triage-hud" aria-label="Keyboard shortcuts">
        <span className="hud-item">
          <kbd className="tf-kbd">J</kbd> / <kbd className="tf-kbd">K</kbd> Next / Prev
        </span>
        <span className="hud-item">
          <kbd className="tf-kbd">M</kbd> Me
        </span>
        <span className="hud-item">
          <kbd className="tf-kbd">N</kbd> Not Me
        </span>
        <span className="hud-item">
          <kbd className="tf-kbd">U</kbd> Unsure
        </span>
        <span className="hud-item">
          <kbd className="tf-kbd">B</kbd> Rule Bug
        </span>
        <span className="hud-item">
          <kbd className="tf-kbd">S</kbd> SFT
        </span>
        <span className="hud-item">
          <kbd className="tf-kbd">E</kbd> Eval
        </span>
        <span className="hud-item">
          <kbd className="tf-kbd">Space</kbd> Select
        </span>
        <span className="hud-item">
          <kbd className="tf-kbd">R</kbd> Open thread
        </span>
        <span className="hud-item">
          <kbd className="tf-kbd">Z</kbd> Undo
        </span>
      </div>
    </div>
  );
};
