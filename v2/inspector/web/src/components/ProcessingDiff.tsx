import React from "react";
import type { RemovedSpan } from "../types";

interface Props {
  textRaw: string;
  textTyped: string;
  pastedText?: string;
  removedSpans?: RemovedSpan[] | null;
}

function renderHighlightedRaw(raw: string, spans: RemovedSpan[] | null | undefined): React.ReactNode {
  if (!spans || !spans.length) return raw;
  const indexed = spans
    .filter((s) => typeof s.start === "number" && typeof s.end === "number" && s.end > s.start)
    .sort((a, b) => (a.start ?? 0) - (b.start ?? 0));
  if (!indexed.length) return raw;

  const nodes: React.ReactNode[] = [];
  let cursor = 0;
  indexed.forEach((s, i) => {
    const start = Math.max(cursor, Math.min(raw.length, s.start ?? 0));
    const end = Math.max(start, Math.min(raw.length, s.end ?? 0));
    if (start > cursor) {
      nodes.push(<span key={`k-${i}`}>{raw.slice(cursor, start)}</span>);
    }
    if (end > start) {
      nodes.push(
        <mark key={`d-${i}`} className="diff-del" title={s.rule || s.note || "Removed span"}>
          {raw.slice(start, end)}
        </mark>
      );
    }
    cursor = end;
  });
  if (cursor < raw.length) {
    nodes.push(<span key="tail">{raw.slice(cursor)}</span>);
  }
  return nodes;
}

export const ProcessingDiff: React.FC<Props> = ({
  textRaw,
  textTyped,
  pastedText,
  removedSpans,
}) => {
  const hasDiff =
    textRaw !== textTyped ||
    Boolean(pastedText) ||
    Boolean(removedSpans && removedSpans.length > 0);
  if (!hasDiff) return null;

  return (
    <div className="diff-box">
      <div className="diff-head">
        <span>
          Processing transformation: raw ({textRaw.length.toLocaleString()}c) -&gt; typed (
          {textTyped.length.toLocaleString()}c)
        </span>
        {removedSpans && removedSpans.length > 0 && (
          <span>
            rules:{" "}
            {removedSpans
              .map((s) => (s.rule || "span") + (s.note ? ` (${s.note})` : ""))
              .join(", ")}
          </span>
        )}
      </div>
      <div className="diff-grid">
        <div className="diff-col">
          <div className="diff-col-title">Original text_raw (removed spans struck)</div>
          {renderHighlightedRaw(textRaw, removedSpans)}
        </div>
        <div className="diff-col">
          <div className="diff-col-title">Cleaned text_typed</div>
          {textTyped || "(empty after cleaning)"}
          {pastedText ? (
            <>
              <div className="diff-col-title" style={{ marginTop: 12 }}>
                Extracted pasted_text ({pastedText.length.toLocaleString()}c)
              </div>
              {pastedText}
            </>
          ) : null}
        </div>
      </div>
    </div>
  );
};
