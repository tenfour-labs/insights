import React from "react";
import { Ban, Bot, Bug, Check, FlaskConical, HelpCircle, Sparkles, UserCheck } from "lucide-react";
import { ICONS } from "../brandAssets";
import type { AuthorOverride, CurationStatus, NotePatchPayload, UserNote } from "../types";
import { Tip } from "./Tooltip";

interface InlineProps {
  eventId: string;
  pipelineAuthor?: string;
  pipelineRule?: string;
  note?: UserNote | null;
  onPatch: (patch: NotePatchPayload, toastLabel: string) => void;
  showLabels?: boolean;
}

/**
 * Clean Obsidian Lucide Line-Art 1-Click Author Override Switch.
 * Pure icons at rest; hover smoothly reveals labels. High contrast on every full-fill card.
 */
export const InlineAuthorSwitch: React.FC<InlineProps> = ({
  eventId,
  pipelineAuthor,
  pipelineRule,
  note,
  onPatch,
  showLabels = false,
}) => {
  const current: AuthorOverride = note?.authorOverride || "";

  const select = (next: AuthorOverride, e: React.MouseEvent) => {
    e.stopPropagation();
    const resolved: AuthorOverride = current === next ? "" : next;
    const label =
      resolved === "darrell"
        ? "Marked as Me (Owner)"
        : resolved === "notDarrell"
        ? "Marked as Not Me (Agent)"
        : resolved === "unsure"
        ? "Marked as Unsure"
        : "Reverted to pipeline author";
    onPatch(
      {
        targetType: "event",
        targetId: eventId,
        authorOverride: resolved,
        merge: true,
      },
      label
    );
  };

  const toggleRuleBug = (e: React.MouseEvent) => {
    e.stopPropagation();
    const next = !note?.ruleBug;
    onPatch(
      {
        targetType: "event",
        targetId: eventId,
        ruleBug: next,
        merge: true,
      },
      next ? "Flagged classifier rule bug" : "Cleared rule bug flag"
    );
  };

  return (
    <div
      className={`author-switch ${current ? "has-selection" : ""} ${showLabels ? "labels-on" : ""}`}
      role="group"
      aria-label="1-click author override"
      onClick={(e) => e.stopPropagation()}
    >
      <Tip
        title={current === "darrell" ? "Override active: Me (Owner)" : "Mark as Me (Owner) [M]"}
        detail={
          current === "darrell"
            ? "Click again to revert to pipeline classification"
            : "1-click save to local overrides"
        }
        meta={pipelineAuthor ? `pipeline=${pipelineAuthor}${pipelineRule ? ` · ${pipelineRule}` : ""}` : undefined}
        accentRgb={ICONS.authorMe.accentRgb}
      >
        <button
          type="button"
          className={`as-icon-btn tone-me ${current === "darrell" ? "is-active" : ""}`}
          onClick={(e) => select("darrell", e)}
          aria-pressed={current === "darrell"}
          aria-label="Mark as Me"
        >
          <UserCheck size={16.5} strokeWidth={1.75} className="as-glyph" />
          <span className="tf-hover-label">
            <span className="tf-hover-label-inner">Me</span>
          </span>
        </button>
      </Tip>

      <Tip
        title={current === "notDarrell" ? "Override active: Not Me" : "Mark as Not Me (Agent) [N]"}
        detail={
          current === "notDarrell"
            ? "Click again to revert to pipeline classification"
            : "Flags that an agent or tool wrote this prompt"
        }
        meta={pipelineAuthor ? `pipeline=${pipelineAuthor}${pipelineRule ? ` · ${pipelineRule}` : ""}` : undefined}
        accentRgb={ICONS.authorNotMe.accentRgb}
      >
        <button
          type="button"
          className={`as-icon-btn tone-notme ${current === "notDarrell" ? "is-active" : ""}`}
          onClick={(e) => select("notDarrell", e)}
          aria-pressed={current === "notDarrell"}
          aria-label="Mark as Not Me"
        >
          <Bot size={16.5} strokeWidth={1.75} className="as-glyph" />
          <span className="tf-hover-label">
            <span className="tf-hover-label-inner">Not Me</span>
          </span>
        </button>
      </Tip>

      <Tip
        title={current === "unsure" ? "Override active: Unsure" : "Mark as Unsure [U]"}
        detail={
          current === "unsure"
            ? "Click again to revert to pipeline classification"
            : "Set aside as ambiguous"
        }
        meta={pipelineAuthor ? `pipeline=${pipelineAuthor}` : undefined}
        accentRgb={ICONS.authorUnsure.accentRgb}
      >
        <button
          type="button"
          className={`as-icon-btn tone-unsure ${current === "unsure" ? "is-active" : ""}`}
          onClick={(e) => select("unsure", e)}
          aria-pressed={current === "unsure"}
          aria-label="Mark as Unsure"
        >
          <HelpCircle size={16.5} strokeWidth={1.75} className="as-glyph" />
          <span className="tf-hover-label">
            <span className="tf-hover-label-inner">Unsure</span>
          </span>
        </button>
      </Tip>

      <span className="as-sep" aria-hidden="true" />

      <Tip
        title={note?.ruleBug ? "Classifier Rule Bug flagged" : "Flag Classifier Rule Bug [B]"}
        detail="Flags this rule for fixing in humanRules.py"
        meta={pipelineRule || undefined}
        accentRgb={ICONS.ruleBug.accentRgb}
      >
        <button
          type="button"
          className={`as-icon-btn tone-bug ${note?.ruleBug ? "is-active" : ""}`}
          onClick={toggleRuleBug}
          aria-pressed={Boolean(note?.ruleBug)}
          aria-label="Flag rule bug"
        >
          <Bug size={16.5} strokeWidth={1.75} className="as-glyph" />
          <span className="tf-hover-label">
            <span className="tf-hover-label-inner">Rule Bug</span>
          </span>
        </button>
      </Tip>
    </div>
  );
};

interface FullCurationProps {
  eventId: string;
  pipelineAuthor?: string;
  pipelineRule?: string;
  note?: UserNote | null;
  onPatch: (patch: NotePatchPayload, toastLabel: string) => void;
}

export const FullCurationPanel: React.FC<FullCurationProps> = ({
  eventId,
  pipelineAuthor,
  pipelineRule,
  note,
  onPatch,
}) => {
  const author: AuthorOverride = note?.authorOverride || "";
  const sft: CurationStatus = note?.sftStatus || "";
  const evStatus: CurationStatus = note?.evalStatus || "";
  const ruleBug = Boolean(note?.ruleBug);

  const pickAuthor = (next: AuthorOverride) => {
    const resolved: AuthorOverride = author === next ? "" : next;
    const label =
      resolved === "darrell"
        ? "Author set to Me (Owner)"
        : resolved === "notDarrell"
        ? "Author set to Not Me (Agent)"
        : resolved === "unsure"
        ? "Author set to Unsure"
        : "Reverted to pipeline author";
    onPatch({ targetType: "event", targetId: eventId, authorOverride: resolved, merge: true }, label);
  };

  const pickCuration = (field: "sftStatus" | "evalStatus", next: CurationStatus) => {
    const cur = field === "sftStatus" ? sft : evStatus;
    const resolved: CurationStatus = cur === next ? "" : next;
    const scope = field === "sftStatus" ? "SFT" : "Eval";
    const label = resolved ? `${scope}: ${resolved}` : `Cleared ${scope} override`;
    onPatch({ targetType: "event", targetId: eventId, [field]: resolved, merge: true }, label);
  };

  const toggleRuleBug = () => {
    const next = !ruleBug;
    onPatch(
      { targetType: "event", targetId: eventId, ruleBug: next, merge: true },
      next ? "Flagged classifier rule bug" : "Cleared rule bug flag"
    );
  };

  const authorChanged = Boolean(author && pipelineAuthor && author !== pipelineAuthor);
  const authorLabel = (a: string) =>
    a === "darrell" ? "Me (Owner)" : a === "notDarrell" ? "Not Me (Agent)" : a === "unsure" ? "Unsure" : a || "none";

  return (
    <div className="curation-hero">
      <div className="curation-hero-head">
        <div>
          <div className="curation-title">Who wrote this prompt?</div>
          <div className="curation-sub">1-click override saves immediately (Z to undo)</div>
        </div>
        {pipelineAuthor && (
          <div className="curation-pipeline-pill">
            Pipeline: <strong>{pipelineAuthor}</strong>
          </div>
        )}
      </div>

      <div className="curation-author-grid" role="group" aria-label="Override author">
        <button
          type="button"
          className={`tf-seg-card tone-me ${author === "darrell" ? "is-active" : ""}`}
          onClick={() => pickAuthor("darrell")}
          aria-pressed={author === "darrell"}
        >
          <UserCheck size={16} strokeWidth={1.7} />
          <span>Me</span>
          <kbd className="tf-kbd">M</kbd>
        </button>
        <button
          type="button"
          className={`tf-seg-card tone-notme ${author === "notDarrell" ? "is-active" : ""}`}
          onClick={() => pickAuthor("notDarrell")}
          aria-pressed={author === "notDarrell"}
        >
          <Bot size={16} strokeWidth={1.7} />
          <span>Not Me</span>
          <kbd className="tf-kbd">N</kbd>
        </button>
        <button
          type="button"
          className={`tf-seg-card tone-unsure ${author === "unsure" ? "is-active" : ""}`}
          onClick={() => pickAuthor("unsure")}
          aria-pressed={author === "unsure"}
        >
          <HelpCircle size={16} strokeWidth={1.7} />
          <span>Unsure</span>
          <kbd className="tf-kbd">U</kbd>
        </button>
      </div>

      {authorChanged && (
        <div className="override-diff-banner">
          <span className="override-diff-dot" />
          <span>
            Overridden: <strong>{pipelineAuthor}</strong>
            {pipelineRule ? <span> ({pipelineRule})</span> : null} &rarr;{" "}
            <strong>{authorLabel(author)}</strong>
          </span>
        </div>
      )}

      <div className="curation-secondary-row">
        <div className="curation-pair">
          <Sparkles size={14} strokeWidth={1.65} className="muted" />
          <span className="curation-pair-label">SFT</span>
          <div className="curation-pair-btns">
            <button
              type="button"
              className={`cur-mini tone-jade ${sft === "include" ? "active" : ""}`}
              onClick={() => pickCuration("sftStatus", "include")}
            >
              <Check size={12} /> Keep
            </button>
            <button
              type="button"
              className={`cur-mini tone-crimson ${sft === "exclude" ? "active" : ""}`}
              onClick={() => pickCuration("sftStatus", "exclude")}
            >
              <Ban size={12} /> Drop
            </button>
          </div>
        </div>

        <div className="curation-pair">
          <FlaskConical size={14} strokeWidth={1.65} className="muted" />
          <span className="curation-pair-label">Eval</span>
          <div className="curation-pair-btns">
            <button
              type="button"
              className={`cur-mini tone-jade ${evStatus === "include" ? "active" : ""}`}
              onClick={() => pickCuration("evalStatus", "include")}
            >
              <Check size={12} /> Keep
            </button>
            <button
              type="button"
              className={`cur-mini tone-crimson ${evStatus === "exclude" ? "active" : ""}`}
              onClick={() => pickCuration("evalStatus", "exclude")}
            >
              <Ban size={12} /> Drop
            </button>
          </div>
        </div>

        <Tip
          title={ruleBug ? "Classifier Rule Bug flagged" : "Flag Classifier Rule Bug [B]"}
          detail="Marks this classifier rule for fixing in humanRules.py"
          meta={pipelineRule || undefined}
          accentRgb={ICONS.ruleBug.accentRgb}
        >
          <button
            type="button"
            className={`cur-mini tone-crimson ${ruleBug ? "active" : ""}`}
            onClick={toggleRuleBug}
          >
            <Bug size={13.5} strokeWidth={1.7} />
            <span>Rule Bug</span>
          </button>
        </Tip>
      </div>
    </div>
  );
};
