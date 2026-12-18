import React from "react";
import { CornerDownRight, Cpu, OctagonX, Paperclip, Terminal, Wrench } from "lucide-react";
import type { BenchmarkOverlay, ExternalLabel, UserNote } from "../types";
import { AtelierIcon } from "./MotionIcons";
import { Tip } from "./Tooltip";

export function fmtNum(n: number | null | undefined): string {
  if (n == null) return "0";
  return n.toLocaleString("en-US");
}

export function fmtTs(iso: string | null | undefined): string {
  if (!iso) return "no timestamp";
  return iso.replace("T", " ").replace("Z", "");
}

export function compactDate(iso: string | null | undefined): string {
  if (!iso) return "";
  return iso.slice(0, 10);
}

export function compactTime(iso: string | null | undefined): string {
  if (!iso) return "";
  return iso.slice(11, 16);
}

export function compactTimeSec(iso: string | null | undefined): string {
  if (!iso) return "";
  return iso.length >= 19 ? iso.slice(11, 19) : iso.slice(11, 16);
}

export const MiniGlyph: React.FC<{
  title: string;
  detail?: string;
  meta?: string;
  accentRgb?: string;
  count?: number | string;
  children: React.ReactNode;
}> = ({ title, detail, meta, accentRgb = "108, 114, 125", count, children }) => (
  <Tip title={title} detail={detail} meta={meta} accentRgb={accentRgb}>
    <span
      className="tf-mini-glyph"
      style={{ "--item-rgb": accentRgb } as React.CSSProperties}
      tabIndex={0}
      aria-label={title}
    >
      {children}
      {count !== undefined && <span className="tf-atelier-count num">{count}</span>}
    </span>
  </Tip>
);

export const RoleKindIcon: React.FC<{ role: string; kind: string; model?: string }> = ({
  role,
  kind,
  model,
}) => {
  if (kind === "thinking") {
    return (
      <MiniGlyph
        title="Model Reasoning"
        detail={model ? `Model: ${model}` : undefined}
        meta={`${role}/${kind}`}
        accentRgb="108, 114, 125"
      >
        <Cpu size={13.5} strokeWidth={1.65} />
      </MiniGlyph>
    );
  }
  if (kind === "tool_call" || kind === "tool_result" || role === "tool") {
    return (
      <MiniGlyph
        title={kind === "tool_call" ? "Tool Call" : "Tool Result"}
        detail={model ? `Model: ${model}` : undefined}
        meta={`${role}/${kind}`}
        accentRgb="108, 114, 125"
      >
        <Wrench size={13} strokeWidth={1.65} />
      </MiniGlyph>
    );
  }
  if (role === "assistant") {
    return (
      <AtelierIcon
        icon="authorNotMe"
        title="Agent Reply"
        detail={model ? `Model: ${model}` : undefined}
        meta={`${role}/${kind}`}
        size={20}
      />
    );
  }
  return (
    <AtelierIcon
      icon="authorMe"
      title={`Event: ${role}/${kind}`}
      detail={model ? `Model: ${model}` : undefined}
      meta={`${role}/${kind}`}
      size={20}
    />
  );
};

/**
 * 100% Icon-First Telemetry Cluster using our modular Nano Banana 3 carved ceramic icons.
 * ZERO default text pills. Hover any icon for smooth label unfurl + full rule/tag tooltip.
 */
export const OverlayStamps: React.FC<{
  author?: string;
  signal?: string;
  modality?: string;
  via?: string;
  rule?: string;
  isCanonical?: boolean;
  onMainPath?: boolean;
  hasSecret?: boolean;
  secretKind?: string;
  piiKinds?: string[];
  labels?: ExternalLabel[];
  benchmark?: BenchmarkOverlay | null;
  note?: UserNote | null;
  removedSpansCount?: number;
  pastedChars?: number;
  attachmentsCount?: number;
  copyOf?: string | null;
  showLabels?: boolean;
}> = ({
  author,
  signal,
  modality,
  via,
  rule,
  isCanonical,
  onMainPath,
  hasSecret,
  secretKind,
  piiKinds,
  labels,
  benchmark,
  note,
  removedSpansCount,
  pastedChars,
  attachmentsCount,
  copyOf,
  showLabels = false,
}) => {
  const effectiveAuthor = note?.authorOverride || author || "";
  const authorOverridden = Boolean(note?.authorOverride && note.authorOverride !== author);

  const authorIcon =
    effectiveAuthor === "darrell"
      ? "authorMe"
      : effectiveAuthor === "notDarrell"
      ? "authorNotMe"
      : "authorUnsure";

  const authorTitle =
    effectiveAuthor === "darrell"
      ? authorOverridden
        ? "Author: Me (Your Override)"
        : "Author: Me (Pipeline)"
      : effectiveAuthor === "notDarrell"
      ? authorOverridden
        ? "Author: Not Me (Your Override)"
        : "Author: Not Me (Pipeline)"
      : effectiveAuthor === "unsure"
      ? authorOverridden
        ? "Author: Unsure (Your Override)"
        : "Author: Unsure (Pipeline)"
      : "";

  const authorDetails: string[] = [];
  if (authorOverridden && author) {
    authorDetails.push(`Overrode pipeline "${author}" → "${note?.authorOverride}"`);
  }
  if (rule) authorDetails.push(`Rule: ${rule}`);
  if (signal && signal !== "none") authorDetails.push(`Signal: ${signal}`);

  return (
    <div className="tf-icon-cluster" onClick={(e) => e.stopPropagation()}>
      {effectiveAuthor && (
        <AtelierIcon
          icon={authorIcon}
          title={authorTitle}
          detail={authorDetails.join(" · ") || undefined}
          meta={rule || undefined}
          overrideRing={authorOverridden}
          showLabel={showLabels}
          label={effectiveAuthor === "darrell" ? "Me" : effectiveAuthor === "notDarrell" ? "Not Me" : "Unsure"}
          size={20}
        />
      )}

      {isCanonical && (
        <AtelierIcon
          icon="canonical"
          title="Canonical Prompt"
          detail="Deduplicated primary copy eligible for post-training"
          meta="is_canonical=true"
          showLabel={showLabels}
          label="Canonical"
          size={20}
        />
      )}

      {copyOf && (
        <AtelierIcon
          icon="duplicate"
          title="Duplicate Copy"
          detail={`Copy of canonical record ${copyOf.slice(0, 12)}`}
          meta={copyOf}
          showLabel={showLabels}
          label="Copy"
          size={19}
        />
      )}

      {onMainPath === false && (
        <AtelierIcon
          icon="treeBranch"
          title="Off Main Branch"
          detail="Located on an alternate branch or regenerated edit path"
          showLabel={showLabels}
          label="Off-Branch"
          size={20}
        />
      )}

      {modality && modality !== "text" && (
        <AtelierIcon
          icon="voiceWave"
          title={`Modality: ${modality}`}
          detail="Spoken or dictated transcription input"
          showLabel={showLabels}
          label="Voice"
          size={20}
        />
      )}

      {via && via !== "direct" && (
        <MiniGlyph title={`Routed via ${via}`} detail="Indirect or queued delivery" accentRgb="212, 150, 83">
          <CornerDownRight size={13} strokeWidth={1.7} />
        </MiniGlyph>
      )}

      {signal === "command" && (
        <MiniGlyph title="Slash Command" detail={rule ? `Rule: ${rule}` : undefined}>
          <Terminal size={13} strokeWidth={1.7} />
        </MiniGlyph>
      )}

      {signal === "interrupt" && (
        <MiniGlyph title="Interrupt / Abort" detail={rule ? `Rule: ${rule}` : undefined} accentRgb="166, 16, 56">
          <OctagonX size={13} strokeWidth={1.7} />
        </MiniGlyph>
      )}

      {removedSpansCount ? (
        <AtelierIcon
          icon="diffShears"
          title={`Removed ${removedSpansCount} span${removedSpansCount > 1 ? "s" : ""}`}
          detail="Text cleaning trimmed wrapper boilerplate"
          count={removedSpansCount}
          showLabel={showLabels}
          label="Diff"
          size={20}
        />
      ) : null}

      {(pastedChars || attachmentsCount) ? (
        <MiniGlyph
          title={
            attachmentsCount
              ? `${attachmentsCount} attachment${attachmentsCount > 1 ? "s" : ""}`
              : `Extracted ${fmtNum(pastedChars)} pasted chars`
          }
          detail={
            pastedChars && attachmentsCount
              ? `Also extracted ${fmtNum(pastedChars)} pasted chars`
              : undefined
          }
          count={attachmentsCount || undefined}
        >
          <Paperclip size={13} strokeWidth={1.7} />
        </MiniGlyph>
      ) : null}

      {(hasSecret || secretKind) && (
        <AtelierIcon
          icon="secretKey"
          title={`Secret Flagged${secretKind ? `: ${secretKind}` : ""}`}
          detail="Contains or sits near a flagged credential"
          meta={secretKind || undefined}
          showLabel={showLabels}
          label="Secret"
          size={20}
        />
      )}

      {piiKinds && piiKinds.length > 0 && (
        <AtelierIcon
          icon="piiShield"
          title={`PII Flagged: ${piiKinds.join(", ")}`}
          detail="Personal identifying fields detected"
          showLabel={showLabels}
          label="PII"
          size={20}
        />
      )}

      {benchmark && (
        <AtelierIcon
          icon="benchmarkFlask"
          title={`BenchmarkV1: ${benchmark.split} (${benchmark.dataClass})`}
          detail={`Task group ${benchmark.taskGroupId}`}
          showLabel={showLabels}
          label={benchmark.split}
          size={20}
        />
      )}

      {labels && labels.length > 0 && (
        <AtelierIcon
          icon="externalTag"
          title={`${labels.length} External Label${labels.length > 1 ? "s" : ""}`}
          detail={labels
            .slice(0, 3)
            .map((l) => `${l.dataset}/${l.labeler}: ${l.label}${l.why ? ` (${l.why.slice(0, 60)})` : ""}`)
            .join(" · ")}
          count={labels.length > 1 ? labels.length : undefined}
          showLabel={showLabels}
          label="Labeled"
          size={20}
        />
      )}

      {note?.ruleBug && (
        <AtelierIcon
          icon="ruleBug"
          title="Classifier Rule Bug Flagged"
          detail={rule ? `Flagged rule: ${rule}` : "Marked by you for rule fix"}
          showLabel={showLabels}
          label="Bug"
          size={20}
        />
      )}

      {note?.sftStatus && (
        <AtelierIcon
          icon="sftSpark"
          title={`SFT: ${note.sftStatus === "include" ? "Keep" : "Drop"}`}
          showLabel={showLabels}
          label={`SFT ${note.sftStatus}`}
          size={20}
        />
      )}

      {(note?.note || (note?.tags && note.tags.length > 0)) && (
        <AtelierIcon
          icon="noteBrush"
          title="Your Review Note"
          detail={note.note || note.tags.join(", ")}
          showLabel={showLabels}
          label="Note"
          size={20}
        />
      )}
    </div>
  );
};
