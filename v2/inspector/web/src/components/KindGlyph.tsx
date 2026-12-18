import React from "react";
import type { EventKindCategoryId } from "../types";

export type KindGlyphId = EventKindCategoryId | "other";

export interface KindCategory {
  id: EventKindCategoryId;
  label: string;
  kinds: string[];
  roles: string[];
}

/** The seven event kinds in their fixed order, with the exact filter each one applies. */
export const KIND_CATEGORIES: readonly KindCategory[] = [
  { id: "prompts", label: "Prompts", kinds: ["message"], roles: ["user"] },
  { id: "replies", label: "Replies", kinds: ["message"], roles: ["assistant"] },
  { id: "reasoning", label: "Reasoning", kinds: ["thinking"], roles: [] },
  { id: "toolCalls", label: "Tool calls", kinds: ["tool_call"], roles: [] },
  { id: "toolResults", label: "Tool results", kinds: ["tool_result"], roles: [] },
  {
    id: "system",
    label: "System",
    kinds: ["system_prompt", "context_injection", "compaction_summary"],
    roles: [],
  },
  { id: "meta", label: "Meta", kinds: ["meta"], roles: [] },
];

const SYSTEM_KINDS = new Set(["system_prompt", "context_injection", "compaction_summary"]);

export function kindCategoryOf(role: string, kind: string): KindGlyphId {
  if (kind === "message" && role === "user") return "prompts";
  if (kind === "message" && role === "assistant") return "replies";
  if (kind === "thinking") return "reasoning";
  if (kind === "tool_call") return "toolCalls";
  if (kind === "tool_result") return "toolResults";
  if (SYSTEM_KINDS.has(kind)) return "system";
  if (kind === "meta") return "meta";
  return "other";
}

export function kindLabel(id: KindGlyphId): string {
  if (id === "other") return "Other";
  return KIND_CATEGORIES.find((k) => k.id === id)?.label || id;
}

function sameSet(a: string[], b: string[]): boolean {
  if (a.length !== b.length) return false;
  const s = new Set(a);
  return b.every((x) => s.has(x));
}

/** Which of the seven kinds the current kind and role filters select, if exactly one. */
export function activeKindCategory(kinds: string[], roles: string[]): EventKindCategoryId | null {
  for (const cat of KIND_CATEGORIES) {
    if (sameSet(kinds, cat.kinds) && sameSet(roles, cat.roles)) return cat.id;
  }
  return null;
}

/**
 * One 14px mark per kind: filled disc (prompt), diamond (reply), ring (reasoning),
 * right and left triangles (tool call, tool result), three rules (system), small dot (meta).
 */
export const KindGlyph: React.FC<{ id: KindGlyphId; size?: number; title?: string }> = ({
  id,
  size = 14,
  title,
}) => {
  let shape: React.ReactNode;
  switch (id) {
    case "prompts":
      shape = <circle cx="7" cy="7" r="4" fill="currentColor" />;
      break;
    case "replies":
      shape = <path d="M7 2.5 11.5 7 7 11.5 2.5 7Z" fill="currentColor" />;
      break;
    case "reasoning":
      shape = <circle cx="7" cy="7" r="3.6" fill="none" stroke="currentColor" strokeWidth="1.4" />;
      break;
    case "toolCalls":
      shape = <path d="M4.5 3 10.5 7 4.5 11Z" fill="currentColor" />;
      break;
    case "toolResults":
      shape = <path d="M9.5 3 3.5 7 9.5 11Z" fill="currentColor" />;
      break;
    case "system":
      shape = (
        <path
          d="M3 4.25h8M3 7h8M3 9.75h8"
          stroke="currentColor"
          strokeWidth="1.3"
          strokeLinecap="round"
        />
      );
      break;
    case "meta":
      shape = <circle cx="7" cy="7" r="1.6" fill="currentColor" />;
      break;
    default:
      shape = (
        <rect x="3.5" y="3.5" width="7" height="7" rx="1" fill="none" stroke="currentColor" strokeWidth="1.2" />
      );
  }
  return (
    <svg
      className="kind-glyph"
      width={size}
      height={size}
      viewBox="0 0 14 14"
      role="img"
      aria-label={title || kindLabel(id)}
    >
      {title ? <title>{title}</title> : null}
      {shape}
    </svg>
  );
};
