import type { FilterState, ViewMode } from "../types";
import { INITIAL_FILTERS } from "../types";
import type { IconKey } from "../brandAssets";

export interface PresetDef {
  id: string;
  label: string;
  detail: string;
  icon: IconKey;
  mode: ViewMode;
  patch: Partial<FilterState>;
}

export const PRESETS: PresetDef[] = [
  {
    id: "canonical-darrell",
    label: "My Prompts",
    detail: "Canonical main-path prompts attributed to me",
    icon: "authorMe",
    mode: "messages",
    patch: { authors: ["darrell"], isCanonical: "true", onMainPath: "true", sort: "ts_desc" },
  },
  {
    id: "unsure-author",
    label: "Unsure Rules",
    detail: "Edge-case prompts where classifier rules were unsure",
    icon: "authorUnsure",
    mode: "messages",
    patch: { authors: ["unsure"], sort: "ts_desc" },
  },
  {
    id: "all-not-darrell",
    label: "Dropped (Not Me)",
    detail: "Messages the rules attributed to agents, tools, or timers",
    icon: "authorNotMe",
    mode: "messages",
    patch: { scope: "all_decisions", authors: ["notDarrell"], sort: "ts_desc" },
  },
  {
    id: "subagent-trees",
    label: "Subagent Trees",
    detail: "Sessions with spawned child subagent threads",
    icon: "treeBranch",
    mode: "sessions",
    patch: { tree: "hasChildren", sort: "last_ts_desc" },
  },
  {
    id: "removed-spans",
    label: "Processing Diffs",
    detail: "Prompts where cleaning removed boilerplate or tool spans",
    icon: "diffShears",
    mode: "messages",
    patch: { hasRemovedSpans: true, sort: "ts_desc" },
  },
  {
    id: "voice-dictation",
    label: "Voice & Dictation",
    detail: "Spoken and dictated prompts",
    icon: "voiceWave",
    mode: "messages",
    patch: { modalities: ["voice", "dictation"], sort: "ts_desc" },
  },
  {
    id: "labeled-sample",
    label: "External Labels",
    detail: "Rows labeled in sample200 and dryRun10",
    icon: "externalTag",
    mode: "messages",
    patch: { hasLabels: true, sort: "ts_desc" },
  },
  {
    id: "benchmark-holdout",
    label: "Benchmark Holdout",
    detail: "BenchmarkV1 test split rows",
    icon: "benchmarkFlask",
    mode: "messages",
    patch: { benchmarkSplits: ["test"], sort: "ts_desc" },
  },
  {
    id: "secrets-flagged",
    label: "Secrets Flagged",
    detail: "Raw events flagged by secret detectors",
    icon: "secretKey",
    mode: "events",
    patch: { hasSecret: "true", sort: "ts_desc" },
  },
  {
    id: "pii-flagged",
    label: "PII Flagged",
    detail: "Messages flagged for personal identifying info",
    icon: "piiShield",
    mode: "messages",
    patch: { hasPii: true, sort: "ts_desc" },
  },
  {
    id: "my-overrides",
    label: "My Overrides",
    detail: "Rows you personally overrode, flagged as rule bugs, or annotated",
    icon: "noteBrush",
    mode: "messages",
    patch: { hasNotes: true, sort: "ts_desc" },
  },
];

export function buildPresetFilters(preset: PresetDef): FilterState {
  return {
    ...INITIAL_FILTERS,
    ...preset.patch,
    offset: 0,
  };
}
