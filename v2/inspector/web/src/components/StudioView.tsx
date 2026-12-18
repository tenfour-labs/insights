import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  Check,
  ChevronLeft,
  ChevronRight,
  Cloud,
  Copy,
  Cpu,
  Eye,
  EyeOff,
  Play,
  RefreshCw,
  RotateCcw,
  ShieldAlert,
  Wrench,
  X,
} from "lucide-react";
import {
  fetchStudioOverview,
  fetchStudioPairs,
  postStudioAdjudicate,
  postStudioCheckpointReplay,
  postStudioNormalizeAdapter,
  postStudioPairGrade,
  postStudioPromoteVersion,
  postStudioReplay,
  postStudioRollbackVersion,
} from "../api";
import { getProductBrand } from "../brandAssets";
import type {
  EvidenceBucket,
  FailureModeId,
  LabelGrade,
  MinedBehavioralSignal,
  MinedBoardIntervention,
  MinedCorrectionPair,
  MinedRlvrTask,
  PairVerdict,
  StudioAdjudicationCandidate,
  StudioCheckpointReplayRun,
  StudioOverviewResponse,
  StudioPairsResponse,
  StudioReplayResponse,
  VerificationStatus,
} from "../types";
import { WarehouseSetupPanel } from "./ErrorBoundary";
import { compactDate, fmtNum } from "./Stamps";
import { RlvrStudioTab } from "./RlvrStudioTab";
import { StudioEpisodeDrawer, type InspectableStudioItem } from "./StudioEpisodeDrawer";
import { TaskWorkbenchView } from "./TaskWorkbenchView";
import { Tip } from "./Tooltip";

interface Props {
  showLabels?: boolean;
  onQueryMs?: (ms: number) => void;
  onRefreshMeta?: () => Promise<unknown> | void;
}

type StudioTab = "tasks" | "curate" | "replay" | "versions" | "recipes" | "rlvr";
type PopId = "inputs" | "hits" | "raw" | "lab";
type Tone = "is-jade" | "is-brass" | "is-crimson" | "is-idle";

const TABS: ReadonlyArray<readonly [StudioTab, string]> = [
  ["tasks", "Tasks"],
  ["curate", "Curate"],
  ["replay", "Replay"],
  ["versions", "Versions"],
  ["recipes", "Recipes"],
  ["rlvr", "Cloud RLVR"],
];

const BUCKET_META: Record<EvidenceBucket, { label: string; hint: string }> = {
  scoped_memory: {
    label: "Scoped memory",
    hint: "Time-bounded personal facts or preferences with a review date",
  },
  versioned_skill: {
    label: "Versioned skill",
    hint: "Repeatable checklist or workflow verified by tests",
  },
  sft_demo: {
    label: "SFT demo",
    hint: "Demonstration eligible for supervised fine-tuning",
  },
  dpo_pair: {
    label: "DPO pair",
    hint: "Equal-context chosen and rejected human correction pair",
  },
  rlvr_verifiable: {
    label: "RLVR verifiable",
    hint: "Deterministic verifier task suitable for RLVR reward rollouts",
  },
  eval_or_omit: {
    label: "Eval or omit",
    hint: "Holdout benchmark item, commercial exclusion row, or secret hit",
  },
};

const HOUSE_CHECKS: ReadonlyArray<{ key: string; name: string }> = [
  { key: "noEmDash", name: "Em dash" },
  { key: "noBannedWords", name: "Banned words" },
  { key: "listsAtMostFive", name: "List length" },
];

const EXTRA_CHECK_NAMES: Record<string, string> = {
  noAssistantWord: "Assistant word",
  hasText: "Has text",
};

const BAR_MAX_PX = 160;
const HIT_PREVIEW_CHARS = 180;

const FAILURE_MODE_OPTIONS: ReadonlyArray<{ id: FailureModeId; label: string }> = [
  { id: "ai_slop_taste", label: "Style mismatch" },
  { id: "skipped_verification", label: "Skipped verification" },
  { id: "overbuilt", label: "Overbuilt / clunky" },
  { id: "missed_intent", label: "Missed intent" },
  { id: "wrong_facts", label: "Wrong facts" },
  { id: "strong_judgment", label: "Strong judgment" },
];

const VERDICT_LABEL: Record<PairVerdict, string> = {
  dpo_pair: "DPO Pair",
  rlvr_verifiable: "RLVR Task",
  scoped_memory: "Memory",
  versioned_skill: "Skill",
  eval_or_omit: "Eval only",
  drop: "Dropped",
};

function initialTab(): StudioTab {
  try {
    const t = new URLSearchParams(window.location.search).get("tab");
    if (t === "tasks" || t === "curate" || t === "replay" || t === "versions" || t === "recipes" || t === "rlvr") return t;
  } catch {
    // Ignore query parse issues
  }
  return "tasks";
}

function fmtPct(v: number | null | undefined): string {
  if (v == null || Number.isNaN(v)) return "Unknown";
  return `${(v * 100).toFixed(1)}%`;
}

function fmtCompactK(n: number): string {
  if (n >= 1000) return `${(n / 1000).toFixed(1)}K`;
  return fmtNum(n);
}

function fmtBytes(bytes: number | null | undefined): string {
  if (bytes == null) return "Unknown";
  if (bytes <= 0) return "0 B";
  if (bytes >= 1e9) return `${(bytes / 1e9).toFixed(2)} GB`;
  if (bytes >= 1e6) return `${(bytes / 1e6).toFixed(1)} MB`;
  if (bytes >= 1e3) return `${(bytes / 1e3).toFixed(1)} KB`;
  return `${bytes} B`;
}

function fmtDay(iso: string | null | undefined): string {
  if (!iso) return "Unknown date";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso.slice(0, 10);
  return d.toLocaleDateString("en-US", {
    month: "short",
    day: "numeric",
    year: "numeric",
    timeZone: "UTC",
  });
}

function fmtDayTimeUtc(iso: string | null | undefined): string {
  if (!iso) return "Unknown";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso.slice(0, 16);
  const monDay = d.toLocaleDateString("en-US", { month: "short", day: "numeric", timeZone: "UTC" });
  const hh = String(d.getUTCHours()).padStart(2, "0");
  const mm = String(d.getUTCMinutes()).padStart(2, "0");
  return `${monDay} · ${hh}:${mm} UTC`;
}

function familyOfProduct(product: string): string {
  return getProductBrand(product).family;
}

function shortModelName(label: string): string {
  const base = (label.replace(/\s*\([^)]*\)\s*$/, "").split("/").pop() || label).trim();
  const parts = base.split("-").filter(Boolean);
  if (parts.length <= 2) return parts.join(" ") || label;
  const sizeIdx = parts.findIndex((p, i) => i > 0 && /^\d+(\.\d+)?[BbMm]$/.test(p));
  return parts.slice(0, sizeIdx > 0 ? sizeIdx + 1 : 2).join(" ");
}

function dataClassTone(dataClass: string): Tone {
  if (dataClass === "cloudSafe") return "is-jade";
  if (dataClass === "droppedSecret") return "is-crimson";
  return "is-brass";
}

function labelGradeTone(grade: LabelGrade | undefined): Tone {
  if (grade === "confirmed") return "is-jade";
  if (grade === "excluded") return "is-crimson";
  if (grade === "weak") return "is-brass";
  return "is-idle";
}

function verificationTone(status: VerificationStatus | undefined): Tone {
  if (status === "proof_verified") return "is-jade";
  if (status === "proof_fixed_unverified") return "is-brass";
  return "is-idle";
}

function verificationLabel(status: VerificationStatus | undefined): string {
  if (status === "proof_verified") return "Proof verified";
  if (status === "proof_fixed_unverified") return "Fixed (unverified)";
  return "Prose claim only";
}

function makeRequestId(): string {
  if (typeof crypto !== "undefined" && typeof crypto.randomUUID === "function") {
    return `studio-${crypto.randomUUID()}`;
  }
  return `studio-${Date.now()}-${Math.random().toString(36).slice(2, 10)}`;
}

const State: React.FC<{ tone: Tone; children: React.ReactNode }> = ({ tone, children }) => (
  <span className="trn-state">
    <span className={`tf-dot ${tone}`} aria-hidden="true" />
    {children}
  </span>
);

const Popover: React.FC<{
  id: PopId;
  open: boolean;
  onClose: () => void;
  label: string;
  className?: string;
  children: React.ReactNode;
}> = ({ id, open, onClose, label, className, children }) => {
  const ref = useRef<HTMLDivElement | null>(null);

  useEffect(() => {
    if (!open) return;
    const onDown = (e: MouseEvent) => {
      const target = e.target as Element | null;
      if (!target) return;
      if (ref.current?.contains(target)) return;
      if (target.closest?.("[data-trn-pop]")) return;
      onClose();
    };
    const onKey = (e: KeyboardEvent) => {
      if (e.key !== "Escape") return;
      e.stopPropagation();
      onClose();
      document.querySelector<HTMLElement>(`[data-trn-pop="${id}"]`)?.focus();
    };
    document.addEventListener("mousedown", onDown);
    document.addEventListener("keydown", onKey, true);
    (ref.current?.querySelector<HTMLElement>("[data-autofocus]") || ref.current)?.focus({ preventScroll: true });
    return () => {
      document.removeEventListener("mousedown", onDown);
      document.removeEventListener("keydown", onKey, true);
    };
  }, [open, onClose, id]);

  if (!open) return null;
  return (
    <div
      ref={ref}
      role="dialog"
      aria-label={label}
      tabIndex={-1}
      className={`tf-popover trn-pop ${className || ""}`}
    >
      {children}
    </div>
  );
};

const CheckDots: React.FC<{ scores: Record<string, any> | null | undefined }> = ({ scores }) => {
  const sc = scores || {};
  const items: Array<{ name: string; tone: Tone; word: string }> = HOUSE_CHECKS.map(({ key, name }) => {
    const v = sc[key];
    return {
      name,
      tone: v === true ? "is-jade" : v === false ? "is-crimson" : "is-idle",
      word: v === true ? "Pass" : v === false ? "Fail" : "Unknown",
    };
  });
  for (const [key, v] of Object.entries(sc)) {
    if (v !== false) continue;
    if (key === "houseStyleAllPass" || HOUSE_CHECKS.some((c) => c.key === key)) continue;
    items.push({ name: EXTRA_CHECK_NAMES[key] || key, tone: "is-crimson", word: "Fail" });
  }
  return (
    <span
      className="trn-dots"
      role="img"
      aria-label={items.map((i) => `${i.name}: ${i.word}`).join(", ")}
    >
      {items.map((i) => (
        <Tip key={i.name} title={i.name} detail={i.word}>
          <span className={`tf-dot ${i.tone}`} />
        </Tip>
      ))}
    </span>
  );
};

const BarRow: React.FC<{ value: number | null | undefined; max: number; text: string; label: string }> = ({
  value,
  max,
  text,
  label,
}) => (
  <div className="trn-bar-row" title={label}>
    {value != null && max > 0 && (
      <span
        className="trn-bar"
        style={{ width: Math.max(8, Math.round((BAR_MAX_PX * value) / max)) }}
        aria-hidden="true"
      />
    )}
    <span>{text}</span>
  </div>
);

const InlineMeter: React.FC<{ value: number | null | undefined; tone?: "jade" | "brass" | "crimson" }> = ({
  value,
  tone = "jade",
}) => {
  const pct = value != null && !Number.isNaN(value) ? Math.max(0, Math.min(100, value * 100)) : null;
  return (
    <span className="trn-meter">
      <span className="trn-meter-track" aria-hidden="true">
        {pct != null && <span className={`trn-meter-fill is-${tone}`} style={{ width: `${pct}%` }} />}
      </span>
      <span className="num">{fmtPct(value)}</span>
    </span>
  );
};

export const StudioView: React.FC<Props> = ({ onQueryMs, onRefreshMeta }) => {
  const [tab, setTab] = useState<StudioTab>(initialTab);
  const [overview, setOverview] = useState<StudioOverviewResponse | null>(null);
  // Before the warehouse is built the server answers { ok, warehouseReady: false, empty: true } and
  // nothing else. `data` stays null then, so no tab reads a field that is absent.
  const warehouseEmpty =
    overview != null && (overview.warehouseReady === false || overview.empty === true || !overview.labIsolation);
  const data = warehouseEmpty ? null : overview;
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [statusNotice, setStatusNotice] = useState<{ ok: boolean; msg: string } | null>(null);

  // Curate controls
  const [curateSource, setCurateSource] = useState<"dpo" | "signals" | "rlvr" | "benchmark">("dpo");
  const [nonAnthropicOnly, setNonAnthropicOnly] = useState<boolean>(false);
  const [toolsBothSides, setToolsBothSides] = useState<boolean>(false);
  const [pairSearch, setPairSearch] = useState<string>("");
  const [dpoOffset, setDpoOffset] = useState<number>(0);
  const [signalsOffset, setSignalsOffset] = useState<number>(0);
  const [rlvrOffset, setRlvrOffset] = useState<number>(0);
  const [dpoPageSize, setDpoPageSize] = useState<number>(24);
  const [signalsPageSize, setSignalsPageSize] = useState<number>(24);
  const [rlvrPageSize, setRlvrPageSize] = useState<number>(24);
  const [inspectedEpisode, setInspectedEpisode] = useState<InspectableStudioItem | null>(null);
  const [pairsData, setPairsData] = useState<StudioPairsResponse | null>(null);
  const [pairsLoading, setPairsLoading] = useState<boolean>(true);
  const [pairModes, setPairModes] = useState<Record<string, FailureModeId>>({});
  const [pairNotes, setPairNotes] = useState<Record<string, string>>({});
  const [expandedPairs, setExpandedPairs] = useState<Record<string, boolean>>({});
  const [bucketOverrides, setBucketOverrides] = useState<Record<string, EvidenceBucket>>({});
  const [busyId, setBusyId] = useState<string | null>(null);

  // Versions & Recipes sub-filters
  const [evalRunFilter, setEvalRunFilter] = useState<"models" | "all">("models");
  const [localModelFilter, setLocalModelFilter] = useState<"llm" | "utility" | "all">("llm");

  // Local checkpoint replay
  const [ckptId, setCkptId] = useState<string>("");
  const [ckptEndpoint, setCkptEndpoint] = useState<string>("http://127.0.0.1:11434/api/chat");
  const [ckptModel, setCkptModel] = useState<string>("");
  const [ckptBusy, setCkptBusy] = useState<boolean>(false);
  const [latestCkptRun, setLatestCkptRun] = useState<StudioCheckpointReplayRun | null>(null);

  // Replay
  const [replayItemId, setReplayItemId] = useState<string>("");
  const [systemPrompt, setSystemPrompt] = useState<string>("");
  const [cloudSafeOnly, setCloudSafeOnly] = useState<boolean>(false);
  const [applied, setApplied] = useState<{ systemPrompt: string; cloudSafeOnly: boolean } | null>(null);
  const [replay, setReplay] = useState<StudioReplayResponse | null>(null);
  const [replayLoading, setReplayLoading] = useState<boolean>(false);
  const [replayError, setReplayError] = useState<string | null>(null);
  const [outcomeShown, setOutcomeShown] = useState<boolean>(false);
  const replaySeq = useRef(0);

  const [openPop, setOpenPop] = useState<PopId | null>(null);
  const [copiedId, setCopiedId] = useState<string | null>(null);

  const closePop = useCallback(() => setOpenPop(null), []);
  const togglePop = useCallback((id: PopId) => setOpenPop((cur) => (cur === id ? null : id)), []);

  const loadOverview = useCallback(
    async (signal?: AbortSignal) => {
      setLoading(true);
      setError(null);
      try {
        const res = await fetchStudioOverview(signal);
        setOverview(res);
        if (typeof res.queryMs === "number") onQueryMs?.(res.queryMs);
        const preferredReplay =
          res.defaultReplayItemId || res.replayCases?.[0]?.itemId || res.adjudicationQueue?.[0]?.itemId || "";
        if (preferredReplay) {
          setReplayItemId((cur) => cur || preferredReplay);
        }
        const versions = res.agentVersions || [];
        const defaultVer =
          versions.find((v) => v.versionId === res.activeRelease?.activeVersionId) || versions[0];
        if (defaultVer) {
          setCkptId((cur) => cur || defaultVer.versionId);
          setCkptModel((cur) => cur || defaultVer.baseModel);
        }
      } catch (e) {
        if ((e as Error).name !== "AbortError") setError(String(e));
      } finally {
        if (!signal?.aborted) setLoading(false);
      }
    },
    [onQueryMs]
  );

  useEffect(() => {
    const ac = new AbortController();
    void loadOverview(ac.signal);
    return () => ac.abort();
  }, [loadOverview]);

  const loadPairs = useCallback(
    async (signal?: AbortSignal) => {
      setPairsLoading(true);
      try {
        const res = await fetchStudioPairs(
          {
            limit: dpoPageSize,
            rlvrLimit: rlvrPageSize,
            signalsLimit: signalsPageSize,
            offset: dpoOffset,
            rlvrOffset,
            signalsOffset,
            nonAnthropicOnly,
            toolsBothSides,
            q: pairSearch,
          },
          signal
        );
        // Before the warehouse is built this answer has no totals. Keep null so nothing reads them.
        setPairsData(res?.totals ? res : null);
      } catch {
        // Non-fatal: Curate still shows Benchmark queue
      } finally {
        if (!signal?.aborted) setPairsLoading(false);
      }
    },
    [
      dpoOffset,
      dpoPageSize,
      nonAnthropicOnly,
      pairSearch,
      rlvrOffset,
      rlvrPageSize,
      signalsOffset,
      signalsPageSize,
      toolsBothSides,
    ]
  );

  useEffect(() => {
    const ac = new AbortController();
    void loadPairs(ac.signal);
    return () => ac.abort();
  }, [loadPairs]);

  const handleGradePair = async (
    item: MinedCorrectionPair | MinedRlvrTask | MinedBehavioralSignal | MinedBoardIntervention,
    verdict: PairVerdict
  ) => {
    setBusyId(item.pairId);
    const chosenMode: FailureModeId =
      pairModes[item.pairId] ??
      item.grade?.failureMode ??
      (item.pairKind === "rlvr" ? "strong_judgment" : item.inferredFailureMode);
    const note = pairNotes[item.pairId] ?? item.grade?.note ?? "";
    const promptPreview =
      item.pairKind === "rlvr"
        ? item.promptText
        : item.pairKind === "intervention"
          ? item.correctionText
          : item.pushbackText;
    const promotionText =
      item.pairKind === "rlvr"
        ? `${item.promptText}\n${item.verifiedReply}`
        : item.pairKind === "intervention"
          ? `${item.quotedExcerpt}\n${item.correctionText}`
          : `${item.pushbackText}\n${item.chosenTurn}`;
    try {
      const res = await postStudioPairGrade({
        pairId: item.pairId,
        pairKind: item.pairKind,
        product: item.product,
        sessionId: item.sessionId,
        seq: item.seq,
        verdict,
        failureMode: chosenMode,
        note,
        promptPreview,
        promotionText,
        decision3ABlocked: item.decision3ABlocked,
        dataClass: item.dataClass,
        requestId: makeRequestId(),
        heardEventIds: item.heardEventIds,
      });
      if (!res.ok || !res.grade) {
        setStatusNotice({ ok: false, msg: res.error || "Grade was refused." });
        return;
      }
      const savedGrade = res.grade;
      const nextLabelGrade: LabelGrade = verdict === "drop" ? "excluded" : "confirmed";
      setPairsData((prev) => {
        if (!prev) return prev;
        return {
          ...prev,
          totals: {
            ...prev.totals,
            gradedTotal: res.gradedTotal ?? prev.totals.gradedTotal,
            byVerdict: res.byVerdict ?? prev.totals.byVerdict,
            byFailureMode: res.byFailureMode ?? prev.totals.byFailureMode,
          },
          correctionPairs: prev.correctionPairs.map((p) =>
            p.pairId === item.pairId
              ? {
                  ...p,
                  grade: savedGrade,
                  labelGrade: nextLabelGrade,
                  candidateType: verdict === "dpo_pair" ? "paired_dpo" : "correction_episode",
                  dpoEligible: verdict === "dpo_pair",
                  track1LocalEligible: verdict === "dpo_pair",
                  track2ExternalEligible: !p.decision3ABlocked && verdict === "dpo_pair",
                }
              : p
          ),
          behavioralSignals: (prev.behavioralSignals || []).map((s) =>
            s.pairId === item.pairId ? { ...s, grade: savedGrade, labelGrade: nextLabelGrade } : s
          ),
          boardInterventions: (prev.boardInterventions || []).map((iv) =>
            iv.pairId === item.pairId ? { ...iv, grade: savedGrade, labelGrade: nextLabelGrade } : iv
          ),
          rlvrTasks: prev.rlvrTasks.map((t) =>
            t.pairId === item.pairId ? { ...t, grade: savedGrade, labelGrade: nextLabelGrade } : t
          ),
          verifiedFindingTasks: (prev.verifiedFindingTasks || []).map((t) =>
            t.pairId === item.pairId ? { ...t, grade: savedGrade, labelGrade: nextLabelGrade } : t
          ),
        };
      });
      if (res.treatmentsSummary) {
        const ts = res.treatmentsSummary;
        setOverview((prev) =>
          prev
            ? {
                ...prev,
                treatmentsSummary: {
                  ...prev.treatmentsSummary,
                  total: Object.values(ts).reduce((a, b) => a + b, 0),
                  byBucket: ts as StudioOverviewResponse["treatmentsSummary"]["byBucket"],
                },
              }
            : prev
        );
      }
      setStatusNotice({ ok: true, msg: `Saved ${VERDICT_LABEL[verdict]} for ${item.pairId.slice(0, 18)}.` });
    } catch (e) {
      setStatusNotice({ ok: false, msg: `Grade failed: ${String(e)}` });
    } finally {
      setBusyId(null);
    }
  };

  const handleRunCheckpointReplay = async (dryRun: boolean) => {
    setCkptBusy(true);
    setStatusNotice(null);
    try {
      const res = await postStudioCheckpointReplay({
        checkpointId: ckptId || "local-checkpoint",
        endpointUrl: ckptEndpoint,
        modelName: ckptModel || ckptId || "local-checkpoint",
        sourceKind: "auto",
        limit: 5,
        dryRun,
      });
      if (!res.ok) {
        setStatusNotice({ ok: false, msg: res.error || "Local checkpoint replay failed." });
        return;
      }
      setLatestCkptRun(res);
      setStatusNotice({
        ok: true,
        msg: dryRun
          ? `Prepared ${res.casesTotal} recorded decision case(s) with truncate=false, shift=false.`
          : `Replayed ${res.casesTotal} case(s) against ${res.modelName}: ${res.casesOk} ok, ${res.casesOverflow} overflow, ${res.casesError} error.`,
      });
      await loadOverview();
    } catch (e) {
      setStatusNotice({ ok: false, msg: `Checkpoint replay error: ${String(e)}` });
    } finally {
      setCkptBusy(false);
    }
  };

  const runReplay = useCallback(
    async (opts: { itemId: string; reveal: boolean; sysPrompt: string; csOnly: boolean }) => {
      const seq = ++replaySeq.current;
      setReplayLoading(true);
      setReplayError(null);
      try {
        const res = await postStudioReplay({
          itemId: opts.itemId || undefined,
          systemPrompt: opts.sysPrompt || undefined,
          revealOutcome: opts.reveal,
          cloudSafeOnly: opts.csOnly,
        });
        if (seq !== replaySeq.current) return;
        if (opts.itemId && res.meta?.itemId && res.meta.itemId !== opts.itemId) {
          setReplay(null);
          setReplayError(`The server answered for case ${res.meta.itemId}, and ${opts.itemId} was requested.`);
          return;
        }
        setReplay(res);
        setOutcomeShown(opts.reveal && !res.outcomeHidden);
        setApplied({ systemPrompt: res.systemPrompt || opts.sysPrompt, cloudSafeOnly: opts.csOnly });
        setSystemPrompt((cur) => cur || res.systemPrompt || "");
      } catch (e) {
        if (seq !== replaySeq.current) return;
        setReplay((cur) => (cur && cur.meta.itemId !== opts.itemId ? null : cur));
        setReplayError(String(e));
      } finally {
        if (seq === replaySeq.current) setReplayLoading(false);
      }
    },
    []
  );

  const selectCase = useCallback(
    (itemId: string) => {
      if (!itemId) return;
      setReplayItemId(itemId);
      setOutcomeShown(false);
      void runReplay({ itemId, reveal: false, sysPrompt: systemPrompt, csOnly: cloudSafeOnly });
    },
    [cloudSafeOnly, runReplay, systemPrompt]
  );

  useEffect(() => {
    if (tab !== "replay" || !replayItemId || replay || replayLoading || replayError) return;
    void runReplay({ itemId: replayItemId, reveal: false, sysPrompt: systemPrompt, csOnly: cloudSafeOnly });
  }, [tab, replayItemId, replay, replayLoading, replayError, runReplay, systemPrompt, cloudSafeOnly]);

  const handleUpdateInputs = () => {
    void runReplay({
      itemId: replayItemId,
      reveal: outcomeShown,
      sysPrompt: systemPrompt,
      csOnly: cloudSafeOnly,
    });
  };

  const handleReveal = () => {
    if (replay && !replay.outcomeHidden) {
      setOutcomeShown(true);
      return;
    }
    void runReplay({
      itemId: replayItemId,
      reveal: true,
      sysPrompt: applied?.systemPrompt ?? systemPrompt,
      csOnly: applied?.cloudSafeOnly ?? cloudSafeOnly,
    });
  };

  const handleAdjudicate = async (item: StudioAdjudicationCandidate, status: "approved" | "rejected") => {
    const chosenBucket = bucketOverrides[item.itemId] || item.adjudicatedBucket || item.recommendedBucket;
    setBusyId(item.itemId);
    setStatusNotice(null);
    try {
      const res = await postStudioAdjudicate({
        itemId: item.itemId,
        sourceEventId: item.sourceEventId,
        bucket: chosenBucket,
        adjudicationStatus: status,
        product: item.product,
        promptPreview: item.promptPreview,
        promotionText: item.promptPreview,
        dataClass: item.dataClass,
        validUntilUtc: item.validUntilUtc,
        rationale: item.recommendedReason,
        decision3ABlocked: item.decision3ABlocked,
        requestId: makeRequestId(),
        heardEventIds: [item.sourceEventId],
      });
      if (!res.ok) {
        setStatusNotice({ ok: false, msg: res.error || "Adjudication was refused." });
        return;
      }
      setStatusNotice({
        ok: true,
        msg: `${status === "approved" ? "Routed" : "Omitted"} ${item.itemId.slice(0, 10)} as ${
          BUCKET_META[chosenBucket].label
        }.`,
      });
      await loadOverview();
    } catch (e) {
      setStatusNotice({ ok: false, msg: String(e) });
    } finally {
      setBusyId(null);
    }
  };

  const handlePromote = async (versionId: string) => {
    setBusyId(versionId);
    setStatusNotice(null);
    try {
      const res = await postStudioPromoteVersion(versionId);
      if (res.ok) {
        setStatusNotice({ ok: true, msg: `Promoted ${versionId}. It is now the active release.` });
        await loadOverview();
      } else {
        const reasons = res.reasons?.length ? ` ${res.reasons.join("; ")}` : "";
        setStatusNotice({ ok: false, msg: `${res.error || "CanaryGate blocked the promotion."}${reasons}` });
      }
    } catch (e) {
      setStatusNotice({ ok: false, msg: String(e) });
    } finally {
      setBusyId(null);
    }
  };

  const handleRollback = async () => {
    setBusyId("rollback");
    setStatusNotice(null);
    try {
      const res = await postStudioRollbackVersion();
      if (res.ok) {
        setStatusNotice({
          ok: true,
          msg: "Rolled back to the previous release. Memory and permissions are unchanged.",
        });
        await loadOverview();
      } else {
        setStatusNotice({ ok: false, msg: res.error || "Rollback failed." });
      }
    } catch (e) {
      setStatusNotice({ ok: false, msg: String(e) });
    } finally {
      setBusyId(null);
    }
  };

  const handleNormalizeAdapter = async (runId: string) => {
    setBusyId(`norm-${runId}`);
    setStatusNotice(null);
    try {
      const res = await postStudioNormalizeAdapter(runId);
      if (res.ok) {
        setStatusNotice({
          ok: true,
          msg: `Bridged ${runId} to mlx_lm format (${res.linkMode}) at ${res.targetDir}`,
        });
        await loadOverview();
      } else {
        setStatusNotice({ ok: false, msg: res.error || "Adapter bridge failed." });
      }
    } catch (e) {
      setStatusNotice({ ok: false, msg: String(e) });
    } finally {
      setBusyId(null);
    }
  };

  const handleCopy = (id: string, text: string) => {
    void navigator.clipboard?.writeText(text);
    setCopiedId(id);
    window.setTimeout(() => setCopiedId((cur) => (cur === id ? null : cur)), 1800);
  };

  const queue = data?.adjudicationQueue || [];
  const replayCases = useMemo(() => {
    if (data?.replayCases && data.replayCases.length > 0) return data.replayCases;
    return queue.map((q) => ({
      itemId: q.itemId,
      tsUtc: q.tsUtc,
      product: q.product,
      promptPreview: q.promptPreview,
      hasRecordedCandidates: false,
    }));
  }, [data, queue]);
  const caseIdx = replayCases.findIndex((q) => q.itemId === replayItemId);
  const manifestCounts = data?.manifest?.counts;
  const splitTotal = (split: Record<string, number> | undefined): number | null =>
    split ? Number(split.train || 0) + Number(split.valid || 0) + Number(split.test || 0) : null;
  const localTotal = splitTotal(manifestCounts?.exportedLocal);
  const cloudSafeTotal = splitTotal(manifestCounts?.exportedCloudSafe);

  const inputsDirty =
    applied != null && (applied.systemPrompt !== systemPrompt || applied.cloudSafeOnly !== cloudSafeOnly);

  const candidates = useMemo(() => (replay?.candidates || []).filter((c) => c.backend !== "reference"), [replay]);
  const referenceRun = useMemo(
    () => (replay?.candidates || []).find((c) => c.backend === "reference") || null,
    [replay]
  );
  const candidateNames = useMemo(() => {
    const shorts = candidates.map((c) => shortModelName(c.label));
    return candidates.map((c, i) =>
      shorts.indexOf(shorts[i]) !== shorts.lastIndexOf(shorts[i]) ? c.label : shorts[i]
    );
  }, [candidates]);

  const outcomeVisible = Boolean(
    replay && outcomeShown && !replay.outcomeHidden && replay.meta.itemId === replayItemId
  );
  const outcomeScores = replay?.historicalOutcomeScores || referenceRun?.scores || null;
  const outcomeText = replay?.historicalOutcome || referenceRun?.output || "";
  const outcomeWords: number | null =
    outcomeVisible && typeof outcomeScores?.words === "number" ? outcomeScores.words : null;
  const maxLatency = Math.max(0, ...candidates.map((c) => c.latencySec ?? 0));
  const maxWords = Math.max(
    0,
    outcomeWords ?? 0,
    ...candidates.map((c) => (typeof c.scores?.words === "number" ? c.scores.words : 0))
  );
  const hitMax = Math.max(0, ...(replay?.retrievalHits || []).map((h) => h.bm25Score || 0));
  const rawJsonText = replay ? JSON.stringify(replay.rawMessagesJson, null, 2) : "";
  const replayStale = Boolean(replay && replayItemId && replay.meta.itemId !== replayItemId);

  // Derived data for Curate pipeline, Versions, and Recipes
  const reasoningFamMap = useMemo(() => {
    const out: Record<string, number> = { claude: 0, codex: 0, gemini: 0, hermes: 0, other: 0 };
    for (const row of data?.reasoningSupply?.byFamily || []) {
      out[row.family] = row.longPlaintext;
    }
    return out;
  }, [data]);
  const totalLongReasoning = data?.reasoningSupply?.totalLongPlaintext || 0;

  const activeVersion = useMemo(() => {
    const versions = data?.agentVersions || [];
    return (
      versions.find((v) => v.status === "active") ||
      versions.find((v) => v.versionId === data?.activeRelease?.activeVersionId) ||
      versions[0] ||
      null
    );
  }, [data]);

  const smokeCount = useMemo(
    () => (data?.agentVersions || []).filter((v) => v.isSmokeRun).length,
    [data]
  );
  const promotableCount = useMemo(
    () =>
      (data?.agentVersions || []).filter(
        (v) => v.status !== "active" && !v.isSmokeRun && (!v.blockReasons || v.blockReasons.length === 0)
      ).length,
    [data]
  );

  const modelEvalRuns = useMemo(
    () => (data?.evalRuns || []).filter((r) => r.backend !== "reference"),
    [data]
  );
  const visibleEvalRuns = evalRunFilter === "models" ? modelEvalRuns : data?.evalRuns || [];

  const cloudRecipes = useMemo(
    () => (data?.recipes || []).filter((r) => r.group === "cloud_zdr"),
    [data]
  );
  const localRecipes = useMemo(
    () => (data?.recipes || []).filter((r) => r.group !== "cloud_zdr"),
    [data]
  );

  const trainableLocalModels = useMemo(
    () => (data?.localModels || []).filter((m) => (m.modelRole || "llm_trainable") === "llm_trainable"),
    [data]
  );
  const utilityLocalModels = useMemo(
    () => (data?.localModels || []).filter((m) => m.modelRole === "audio_ocr_utility"),
    [data]
  );
  const visibleLocalModels =
    localModelFilter === "llm"
      ? trainableLocalModels
      : localModelFilter === "utility"
        ? utilityLocalModels
        : data?.localModels || [];

  const signalsCombinedCount =
    (pairsData?.totals?.behavioralSignalsTotal || 0) + (pairsData?.totals?.boardInterventionsTotal || 0);

  const audit = data?.cloudSafeAudit;
  const tombstones = data?.tombstones;
  const gpuLock = data?.labIsolation?.gpuLock;
  const mlxBinaries = data?.labIsolation?.mlxBinaries;

  const labDetails = data && (
    <>
      <div className="trn-pop-head">
        <div className="tf-popover-title">Lab details</div>
        <button type="button" className="tf-iconbtn" onClick={closePop} aria-label="Close lab details">
          <X size={14} />
        </button>
      </div>
      <div className="trn-pop-group">
        <h3>Release</h3>
        <dl className="tf-kv">
          <dt>Active</dt>
          <dd>{data.activeRelease?.label || "Unknown"}</dd>
          <dt>Version</dt>
          <dd className="mono">{data.activeRelease?.activeVersionId || "Unknown"}</dd>
          <dt>Previous</dt>
          <dd className="mono">{data.activeRelease?.previousVersionId || "None"}</dd>
          <dt>Promoted</dt>
          <dd className="num">{fmtDay(data.activeRelease?.promotedAtUtc)}</dd>
          <dt>Memory</dt>
          <dd>
            {data.activeRelease == null ? "Unknown" : data.activeRelease.memoryPreserved ? "Preserved" : "Changed"}
          </dd>
        </dl>
      </div>
      <div className="trn-pop-group">
        <h3>Dataset</h3>
        <dl className="tf-kv">
          <dt>Local rows</dt>
          <dd className="num">{localTotal == null ? "Unknown" : fmtNum(localTotal)}</dd>
          <dt>cloudSafe rows</dt>
          <dd className="num">{cloudSafeTotal == null ? "Unknown" : fmtNum(cloudSafeTotal)}</dd>
          <dt>Decision 3A held out</dt>
          <dd className="num">
            {manifestCounts?.dropped?.excludedAnthropic3A == null
              ? "Unknown"
              : fmtNum(manifestCounts.dropped.excludedAnthropic3A)}
          </dd>
          <dt>Split overlap</dt>
          <dd className="num">
            {data.manifest?.leakageCheck?.groupOverlap == null
              ? "Unknown"
              : `${fmtNum(data.manifest.leakageCheck.groupOverlap)} groups`}
          </dd>
        </dl>
      </div>
      <div className="trn-pop-group">
        <h3>Screening</h3>
        <dl className="tf-kv">
          <dt>Rows scanned</dt>
          <dd className="num">{audit?.available ? fmtNum(audit.scannedRows) : "Unknown"}</dd>
          <dt>Secret hits</dt>
          <dd className="num">{audit ? fmtNum(audit.secretHitRows) : "Unknown"}</dd>
          <dt>PII hits</dt>
          <dd className="num">{audit ? fmtNum(audit.piiHitRows) : "Unknown"}</dd>
          <dt>Clean</dt>
          <dd className="num">{audit?.cleanPct == null ? "Unknown" : `${audit.cleanPct}%`}</dd>
          {(audit?.topRules || []).map((r) => (
            <React.Fragment key={r.rule}>
              <dt className="mono">{r.rule}</dt>
              <dd className="num">{fmtNum(r.count)}</dd>
            </React.Fragment>
          ))}
        </dl>
      </div>
      <div className="trn-pop-group">
        <h3>Tombstones</h3>
        <dl className="tf-kv">
          <dt>Outbound</dt>
          <dd>
            <State tone={tombstones?.outboundReady ? "is-jade" : "is-brass"}>
              {tombstones ? (tombstones.outboundReady ? "Ready" : "Stale") : "Unknown"}
            </State>
          </dd>
          <dt>Forgotten</dt>
          <dd className="num">{tombstones ? fmtNum(tombstones.forgottenCount) : "Unknown"}</dd>
          <dt>Excluded events</dt>
          <dd className="num">{tombstones ? fmtNum(tombstones.excludedEventsCount) : "Unknown"}</dd>
        </dl>
      </div>
      <div className="trn-pop-group">
        <h3>Local runtime</h3>
        <dl className="tf-kv">
          <dt>GPU</dt>
          <dd>
            {gpuLock ? (
              <State tone={gpuLock.locked ? "is-crimson" : "is-jade"}>{gpuLock.locked ? "Locked" : "Free"}</State>
            ) : (
              "Unknown"
            )}
          </dd>
          {gpuLock?.locked && gpuLock.holder && (
            <>
              <dt>Lock holder</dt>
              <dd className="code-mono">{JSON.stringify(gpuLock.holder)}</dd>
            </>
          )}
          {(
            [
              ["mlx_lm.lora", mlxBinaries?.mlxLora],
              ["mlx_lm.fuse", mlxBinaries?.mlxFuse],
              ["mlx_lm.server", mlxBinaries?.mlxServer],
            ] as const
          ).map(([name, ready]) => (
            <React.Fragment key={name}>
              <dt className="mono">{name}</dt>
              <dd>
                {mlxBinaries ? (
                  <State tone={ready ? "is-jade" : "is-crimson"}>{ready ? "Ready" : "Missing"}</State>
                ) : (
                  "Unknown"
                )}
              </dd>
            </React.Fragment>
          ))}
          <dt>Lab environment</dt>
          <dd>
            <State tone={data.labIsolation.isolatedEnvReady ? "is-jade" : "is-brass"}>
              {data.labIsolation.isolatedEnvReady
                ? `Isolated (${data.labIsolation.envMode || "allowlist"})`
                : "Not ready"}
            </State>
          </dd>
          <dt>Host env stripped</dt>
          <dd className="num">
            {fmtNum(data.labIsolation.strippedHostEnvCount ?? data.labIsolation.liveSecretsStrippedCount)}
          </dd>
          <dt>Live keys stripped</dt>
          <dd className="num">{fmtNum(data.labIsolation.liveSecretsStrippedCount)}</dd>
          {data.revisionsSummary && (
            <>
              <dt>Judgment revisions</dt>
              <dd className="num">{fmtNum(data.revisionsSummary.totalRevisions)}</dd>
            </>
          )}
        </dl>
      </div>
      <div className="trn-pop-group">
        <h3>Storage</h3>
        <dl className="tf-kv">
          <dt>Studio state</dt>
          <dd className="mono">studioState.sqlite</dd>
          <dt>Release pointer</dt>
          <dd className="mono">activeAgentRelease.json</dd>
          <dt>Last scan</dt>
          <dd className="num">{typeof data.queryMs === "number" ? `${data.queryMs.toFixed(1)} ms` : "Unknown"}</dd>
        </dl>
      </div>
    </>
  );

  return (
    <div className="trn-view">
      {/* Unified TenFour Training Hub Header */}
      <header className="trn-top">
        <div className="trn-top-row">
          <div className="trn-head-left">
            <h1 className="trn-title">Training Hub</h1>
            <div className="trn-subtitle">
              {activeVersion && (
                <span>
                  Active:{" "}
                  <strong className="mono">{shortModelName(activeVersion.baseModel)}</strong>{" "}
                  <span className="num">({fmtPct(activeVersion.candidatePass)})</span>
                </span>
              )}
              {totalLongReasoning > 0 && (
                <>
                  <span className="trn-sep">·</span>
                  <span className="num">{fmtCompactK(totalLongReasoning)} plaintext traces</span>
                </>
              )}
              {gpuLock && (
                <>
                  <span className="trn-sep">·</span>
                  <State tone={gpuLock.locked ? "is-crimson" : "is-jade"}>
                    {gpuLock.locked ? "GPU locked" : "M5 Max free"}
                  </State>
                </>
              )}
            </div>
          </div>

          <div className="trn-top-right">
            {tab === "replay" && replayCases.length > 0 && (
              <div className="trn-stepper" role="group" aria-label="Replay case">
                <button
                  type="button"
                  className="tf-iconbtn"
                  aria-label="Previous case"
                  disabled={caseIdx <= 0}
                  onClick={() => selectCase(replayCases[caseIdx - 1].itemId)}
                >
                  <ChevronLeft size={14} />
                </button>
                <Tip title="Replay inputs" detail="Pick a case and edit the system prompt">
                  <button
                    type="button"
                    className="trn-quiet"
                    data-trn-pop="inputs"
                    aria-haspopup="dialog"
                    aria-expanded={openPop === "inputs"}
                    aria-label={`Case ${caseIdx + 1} of ${replayCases.length}. Open replay inputs`}
                    onClick={() => togglePop("inputs")}
                  >
                    {caseIdx >= 0 ? caseIdx + 1 : 1} / {replayCases.length}
                  </button>
                </Tip>
                <button
                  type="button"
                  className="tf-iconbtn"
                  aria-label="Next case"
                  disabled={caseIdx < 0 || caseIdx >= replayCases.length - 1}
                  onClick={() => selectCase(replayCases[caseIdx + 1].itemId)}
                >
                  <ChevronRight size={14} />
                </button>
              </div>
            )}

            <span className="trn-anchor">
              <button
                type="button"
                className="tf-pill"
                data-trn-pop="lab"
                aria-haspopup="dialog"
                aria-expanded={openPop === "lab"}
                disabled={!data}
                onClick={() => togglePop("lab")}
              >
                <span
                  className={`tf-dot ${
                    tombstones?.outboundReady && gpuLock && !gpuLock.locked ? "is-jade" : "is-brass"
                  }`}
                  aria-hidden="true"
                />
                Lab details
              </button>
              <Popover
                id="lab"
                open={openPop === "lab" && Boolean(data)}
                onClose={closePop}
                label="Lab details"
                className="is-right"
              >
                {labDetails}
              </Popover>
            </span>

            <Tip title="Refresh" detail="Scan models, checkpoints, reasoning supply, and versions again">
              <button
                type="button"
                className="tf-iconbtn"
                onClick={() => void loadOverview()}
                aria-label="Refresh training data"
              >
                <RefreshCw size={14} strokeWidth={1.75} className={loading ? "trn-spin" : ""} />
              </button>
            </Tip>
          </div>
        </div>

        <div className="trn-nav-row">
          <div className="tf-tabs" role="tablist" aria-label="Training sections">
            {TABS.map(([id, lbl]) => {
              const badge =
                id === "versions" && data
                  ? fmtNum((data.agentVersions || []).length)
                  : id === "recipes" && data
                    ? fmtNum((data.recipes || []).length)
                    : null;
              return (
                <button
                  key={id}
                  type="button"
                  role="tab"
                  id={`trn-tab-${id}`}
                  aria-selected={tab === id}
                  aria-controls="trn-panel"
                  className="tf-tab"
                  onClick={() => {
                    setTab(id);
                    setOpenPop(null);
                  }}
                >
                  <span>{lbl}</span>
                  {badge && <span className="trn-tab-badge num">{badge}</span>}
                </button>
              );
            })}
          </div>
        </div>
      </header>

      {(error || statusNotice) && (
        <div className="trn-notice" role="status" aria-live="polite">
          <span className={`tf-dot ${error || !statusNotice?.ok ? "is-crimson" : "is-jade"}`} aria-hidden="true" />
          <span>{error || statusNotice?.msg}</span>
          {!error && (
            <button
              type="button"
              className="tf-iconbtn"
              onClick={() => setStatusNotice(null)}
              aria-label="Dismiss message"
            >
              <X size={13} />
            </button>
          )}
        </div>
      )}

      {loading && !data && !warehouseEmpty && tab !== "tasks" && <div className="tf-note">Loading training data</div>}

      {warehouseEmpty && tab !== "tasks" && (
        <div className="trn-body" id="trn-panel" role="tabpanel" aria-labelledby={`trn-tab-${tab}`}>
          <WarehouseSetupPanel
            subject="Training"
            onRefresh={() => {
              void onRefreshMeta?.();
              void loadOverview();
              void loadPairs();
            }}
            refreshing={loading}
          />
        </div>
      )}

      {/* ================================================================= TASKS */}
      {tab === "tasks" && (
        <div className="trn-body" id="trn-panel" role="tabpanel" aria-labelledby="trn-tab-tasks">
          <TaskWorkbenchView />
        </div>
      )}

      {/* ================================================================ CURATE */}
      {data && tab === "curate" && (
        <div className="trn-body" id="trn-panel" role="tabpanel" aria-labelledby="trn-tab-curate">
          <div className="trn-stack">
            {/* Hero Distillation & Training Signal Supply Strip */}
            <section className="trn-kpi-grid is-four" aria-label="Warehouse training signal supply">
              <div className="trn-kpi-card">
                <div className="trn-kpi-k">Plaintext Reasoning</div>
                <div className="trn-kpi-v num">
                  {data.reasoningSupply?.available ? fmtNum(totalLongReasoning) : "Unknown"}
                </div>
                {data.reasoningSupply?.available && totalLongReasoning > 0 && (
                  <div className="trn-supply-bar" aria-hidden="true">
                    <span
                      style={{
                        width: `${Math.max(2, (reasoningFamMap.claude / totalLongReasoning) * 100)}%`,
                        background: "var(--fill-claude)",
                      }}
                    />
                    <span
                      style={{
                        width: `${Math.max(2, (reasoningFamMap.codex / totalLongReasoning) * 100)}%`,
                        background: "var(--fill-codex)",
                      }}
                    />
                    <span
                      style={{
                        width: `${Math.max(2, (reasoningFamMap.gemini / totalLongReasoning) * 100)}%`,
                        background: "var(--fill-gemini)",
                      }}
                    />
                    <span
                      style={{
                        width: `${Math.max(
                          1,
                          ((reasoningFamMap.other + reasoningFamMap.hermes) / totalLongReasoning) * 100
                        )}%`,
                        background: "var(--other)",
                      }}
                    />
                  </div>
                )}
                <p className="trn-kpi-sub num">
                  {data.reasoningSupply?.available
                    ? `${fmtCompactK(reasoningFamMap.claude)} Claude · ${fmtCompactK(
                        reasoningFamMap.codex
                      )} Codex · ${fmtCompactK(reasoningFamMap.gemini)} Gemini`
                    : "Long traces (>= 200 chars)"}
                </p>
              </div>

              <div className="trn-kpi-card">
                <div className="trn-kpi-k">Correction Episodes</div>
                <div className="trn-kpi-v num">
                  {pairsData?.available ? fmtNum(pairsData.totals.dpoPoolTotal) : "—"}
                </div>
                <p className="trn-kpi-sub num">
                  {data.reasoningSupply?.available
                    ? `${fmtNum(data.reasoningSupply.dualToolCorrections)} with tools on both sides · ${fmtNum(
                        pairsData?.totals.gradedTotal || 0
                      )} graded`
                    : `${fmtNum(pairsData?.totals.gradedTotal || 0)} graded`}
                </p>
              </div>

              <div className="trn-kpi-card">
                <div className="trn-kpi-k">Behavioral Signals</div>
                <div className="trn-kpi-v num">{pairsData?.available ? fmtNum(signalsCombinedCount) : "—"}</div>
                <p className="trn-kpi-sub num">
                  {pairsData?.totals.behavioralSignalsByType
                    ? `${fmtNum(pairsData.totals.behavioralSignalsByType.interrupt || 0)} interrupts · ${fmtNum(
                        pairsData.totals.behavioralSignalsByType.toolRejection || 0
                      )} rejections · ${fmtNum(pairsData.totals.boardInterventionsTotal || 0)} board`
                    : "Interrupts, tool rejections, undo, feedback"}
                </p>
              </div>

              <div className="trn-kpi-card">
                <div className="trn-kpi-k">Verifiable Leads (RLVR)</div>
                <div className="trn-kpi-v num">
                  {pairsData?.available ? fmtNum(pairsData.totals.verifiedFindingsTotal || 0) : "—"}
                </div>
                <p className="trn-kpi-sub num">
                  {pairsData?.available
                    ? `board mining leads · ${fmtNum(pairsData.totals.rlvrPoolTotal)} tool runs`
                    : "Board findings & multi-tool trajectories"}
                </p>
              </div>
            </section>

            {/* Compact Post-Training Routing Strip */}
            <section className="trn-routing-bar" aria-label="Post-training routing counts">
              <div className="trn-routing-title">
                <span>Routed ledger</span>
                <span className="trn-chip num">{fmtNum(data.treatmentsSummary.total)} routed</span>
              </div>
              <div className="trn-routing-pills">
                {data.evidenceBuckets.map((b) => {
                  const val = data.treatmentsSummary.byBucket[b] || 0;
                  return (
                    <Tip key={b} title={BUCKET_META[b].label} detail={BUCKET_META[b].hint}>
                      <span className={`trn-route-pill ${val > 0 ? "is-nonzero" : ""}`}>
                        <span>{BUCKET_META[b].label}</span>
                        <strong className="num">{fmtNum(val)}</strong>
                      </span>
                    </Tip>
                  );
                })}
              </div>
            </section>

            {/* Locked Non-Jumping Curation Toolbar */}
            <div className="trn-toolbar">
              <div className="trn-seg" role="group" aria-label="Curation source">
                <button
                  type="button"
                  aria-pressed={curateSource === "dpo"}
                  onClick={() => setCurateSource("dpo")}
                >
                  Correction episodes
                </button>
                <button
                  type="button"
                  aria-pressed={curateSource === "signals"}
                  onClick={() => setCurateSource("signals")}
                >
                  Signals <span className="trn-seg-num num">{fmtNum(signalsCombinedCount)}</span>
                </button>
                <button
                  type="button"
                  aria-pressed={curateSource === "rlvr"}
                  onClick={() => setCurateSource("rlvr")}
                >
                  Verifiable tasks (RLVR)
                </button>
                <button
                  type="button"
                  aria-pressed={curateSource === "benchmark"}
                  onClick={() => setCurateSource("benchmark")}
                >
                  Benchmark queue <span className="trn-seg-num num">{fmtNum(queue.length)}</span>
                </button>
              </div>

              <div className="trn-toolbar-right">
                {curateSource !== "benchmark" ? (
                  <>
                    <input
                      type="search"
                      className="tf-field trn-search-input"
                      placeholder="Filter prompt, reply, session, or repo..."
                      value={pairSearch}
                      onChange={(e) => {
                        setPairSearch(e.target.value);
                        setDpoOffset(0);
                        setSignalsOffset(0);
                        setRlvrOffset(0);
                      }}
                    />
                    {curateSource === "dpo" && (
                      <Tip
                        title="Tools on both sides"
                        detail="Show only correction episodes with executed tool calls in both Attempt 1 and Attempt 2"
                      >
                        <label className={`trn-toggle-pill ${toolsBothSides ? "is-on" : ""}`}>
                          <input
                            type="checkbox"
                            checked={toolsBothSides}
                            onChange={(e) => {
                              setToolsBothSides(e.target.checked);
                              setDpoOffset(0);
                            }}
                          />
                          <span>Tools on both sides</span>
                        </label>
                      </Tip>
                    )}
                    <Tip
                      title="Commercial-clean filter (Decision 3A)"
                      detail="Private local and ZDR runs include all labs by default. Enable only when building commercial-clean exports."
                    >
                      <label className={`trn-toggle-pill ${nonAnthropicOnly ? "is-on" : ""}`}>
                        <input
                          type="checkbox"
                          checked={nonAnthropicOnly}
                          onChange={(e) => {
                            setNonAnthropicOnly(e.target.checked);
                            setDpoOffset(0);
                            setSignalsOffset(0);
                            setRlvrOffset(0);
                          }}
                        />
                        <span>Commercial-clean only</span>
                      </label>
                    </Tip>
                  </>
                ) : (
                  <span className="trn-chip mono">{fmtNum(queue.length)} frozen holdout items</span>
                )}
              </div>
            </div>

            {/* Source 1: Correction Episodes */}
            {curateSource === "dpo" && (
              <section className="trn-list-section" aria-label="Mined multi-turn correction pairs">
                <div className="trn-h">
                  <h2>
                    Mined correction episodes
                    <span className="trn-count">
                      {pairsLoading
                        ? "Mining corpus.duckdb..."
                        : (() => {
                            const cnt = pairsData?.correctionPairs.length || 0;
                            const start = cnt > 0 ? (pairsData?.pagination?.dpo.offset ?? dpoOffset) + 1 : 0;
                            const end = (pairsData?.pagination?.dpo.offset ?? dpoOffset) + cnt;
                            return `Showing ${fmtNum(start)}–${fmtNum(end)} of ${fmtNum(
                              pairsData?.pagination?.dpo.filteredTotal ??
                                (nonAnthropicOnly
                                  ? pairsData?.totals.dpoNonAnthropicTotal || 0
                                  : pairsData?.totals.dpoPoolTotal || 0)
                            )} matching · ${fmtNum(pairsData?.totals.gradedTotal || 0)} graded`;
                          })()}
                    </span>
                  </h2>
                  <div className="trn-pager">
                    <button
                      type="button"
                      className="tf-btn is-quiet trn-btn-sm"
                      disabled={pairsLoading || dpoOffset <= 0}
                      onClick={() => setDpoOffset((v) => Math.max(0, v - dpoPageSize))}
                    >
                      <ChevronLeft size={12} /> Prev
                    </button>
                    <button
                      type="button"
                      className="tf-btn is-quiet trn-btn-sm"
                      disabled={pairsLoading || !pairsData?.pagination?.dpo.hasMore}
                      onClick={() =>
                        setDpoOffset((v) => pairsData?.pagination?.dpo.nextOffset ?? v + dpoPageSize)
                      }
                    >
                      Next <ChevronRight size={12} />
                    </button>
                    <select
                      aria-label="Correction page size"
                      className="tf-field trn-select"
                      value={dpoPageSize}
                      onChange={(e) => {
                        setDpoPageSize(Number(e.target.value));
                        setDpoOffset(0);
                      }}
                    >
                      <option value={24}>24 / page</option>
                      <option value={50}>50 / page</option>
                      <option value={100}>100 / page</option>
                      <option value={200}>200 / page</option>
                    </select>
                  </div>
                </div>

                {!pairsLoading && (!pairsData || pairsData.correctionPairs.length === 0) && (
                  <div className="trn-card">
                    <p className="trn-hint">No multi-turn correction episodes matched this filter.</p>
                  </div>
                )}

                <div className="trn-ep-list">
                  {(pairsData?.correctionPairs || []).map((pair) => {
                    const selectedMode =
                      pairModes[pair.pairId] ?? pair.grade?.failureMode ?? pair.inferredFailureMode;
                    const noteVal = pairNotes[pair.pairId] ?? pair.grade?.note ?? "";
                    const expanded = Boolean(expandedPairs[pair.pairId]);
                    const isBusy = busyId === pair.pairId;
                    return (
                      <article key={pair.pairId} className="trn-ep-card">
                        <div className={`trn-row-top trn-prov-bar card-${familyOfProduct(pair.product)}`}>
                          <div className="trn-row-meta">
                            <strong>{getProductBrand(pair.product).label}</strong>
                            <span className="mono">{fmtDay(pair.tsUtc)}</span>
                            <span className="mono">turn #{pair.turnIndex}</span>
                            {pair.modelAfter && <span className="mono">{shortModelName(pair.modelAfter)}</span>}
                            <State tone={dataClassTone(pair.dataClass)}>{pair.dataClass}</State>
                            <State tone={labelGradeTone(pair.labelGrade)}>
                              grade: {pair.labelGrade || "weak"}
                            </State>
                            {pair.dpoEligible ? (
                              <State tone="is-jade">Paired DPO</State>
                            ) : (
                              <Tip
                                title="Correction episode"
                                detail="The second turn saw pushback that the first turn did not. Confirm as Paired DPO only after reviewing prompt equivalence."
                              >
                                <State tone="is-brass">Correction episode</State>
                              </Tip>
                            )}
                            {pair.decision3ABlocked && <State tone="is-idle">Private (Local + ZDR)</State>}
                            {pair.grade && (
                              <State tone={pair.grade.verdict === "drop" ? "is-crimson" : "is-jade"}>
                                {VERDICT_LABEL[pair.grade.verdict]}
                              </State>
                            )}
                          </div>

                          <div className="trn-row-actions">
                            <select
                              aria-label={`Failure mode for ${pair.pairId}`}
                              className="tf-field trn-select"
                              value={selectedMode}
                              onChange={(e) =>
                                setPairModes((prev) => ({
                                  ...prev,
                                  [pair.pairId]: e.target.value as FailureModeId,
                                }))
                              }
                            >
                              {FAILURE_MODE_OPTIONS.map((opt) => (
                                <option key={opt.id} value={opt.id}>
                                  {opt.label}
                                </option>
                              ))}
                            </select>
                            <button
                              type="button"
                              className={`tf-btn trn-btn-sm ${pair.grade?.verdict === "dpo_pair" ? "is-primary" : ""}`}
                              disabled={isBusy}
                              onClick={() => void handleGradePair(pair, "dpo_pair")}
                            >
                              <Check size={12} /> Keep DPO
                            </button>
                            <button
                              type="button"
                              className="tf-btn is-quiet trn-btn-sm"
                              disabled={isBusy}
                              onClick={() => void handleGradePair(pair, "versioned_skill")}
                            >
                              Skill
                            </button>
                            <button
                              type="button"
                              className="tf-btn is-quiet trn-btn-sm"
                              disabled={isBusy}
                              onClick={() => void handleGradePair(pair, "scoped_memory")}
                            >
                              Memory
                            </button>
                            <button
                              type="button"
                              className="tf-btn is-quiet trn-btn-sm"
                              disabled={isBusy}
                              onClick={() => void handleGradePair(pair, "drop")}
                            >
                              <X size={12} /> Drop
                            </button>
                          </div>
                        </div>

                        <div className="trn-pair-grid">
                          <div className="trn-turn-box is-attempt1">
                            <div className="trn-pair-lbl mono">
                              Attempt 1 (before intervention
                              {(pair.toolCallsBefore ?? 0) > 0 ? ` · ${pair.toolCallsBefore} tools` : ""})
                            </div>
                            <p className={`trn-pair-body ${expanded ? "is-expanded" : ""}`}>{pair.rejectedTurn}</p>
                          </div>

                          <div className="trn-turn-box is-intervention">
                            <div className="trn-pair-lbl mono">My intervention ({pair.modality})</div>
                            <p className="trn-pair-body is-expanded">{pair.pushbackText}</p>
                          </div>

                          <div className="trn-turn-box is-attempt2">
                            <div className="trn-pair-lbl mono">
                              Attempt 2 (after intervention
                              {pair.toolCallsAfter > 0 ? ` · ${pair.toolCallsAfter} tools` : ""}
                              {pair.grade ? "" : " · outcome unconfirmed"})
                            </div>
                            <p className={`trn-pair-body ${expanded ? "is-expanded" : ""}`}>{pair.chosenTurn}</p>
                          </div>
                        </div>

                        <div className="trn-pair-foot">
                          <input
                            type="text"
                            className="tf-field trn-note-input"
                            placeholder="Optional rationale for post-training weight or rubric rule..."
                            value={noteVal}
                            onChange={(e) =>
                              setPairNotes((prev) => ({ ...prev, [pair.pairId]: e.target.value }))
                            }
                          />
                          <div className="trn-row-actions">
                            <button
                              type="button"
                              className="tf-btn trn-btn-sm"
                              onClick={() => setInspectedEpisode(pair)}
                            >
                              <Eye size={12} /> Inspect episode, tools &amp; loss
                            </button>
                            <button
                              type="button"
                              className="trn-quiet"
                              onClick={() =>
                                setExpandedPairs((prev) => ({ ...prev, [pair.pairId]: !prev[pair.pairId] }))
                              }
                            >
                              {expanded ? "Collapse turns" : "Expand turns"}
                            </button>
                          </div>
                        </div>
                      </article>
                    );
                  })}
                </div>
              </section>
            )}

            {/* Source 2: Behavioral Signals & Interventions */}
            {curateSource === "signals" && (
              <section className="trn-list-section" aria-label="Behavioral signals and board interventions">
                <div className="trn-h">
                  <h2>
                    Behavioral signals &amp; interventions
                    <span className="trn-count">
                      {pairsLoading
                        ? "Scanning human_messages and boards..."
                        : (() => {
                            const cnt = pairsData?.behavioralSignals?.length || 0;
                            const start = cnt > 0 ? (pairsData?.pagination?.signals.offset ?? signalsOffset) + 1 : 0;
                            const end = (pairsData?.pagination?.signals.offset ?? signalsOffset) + cnt;
                            return `Showing ${fmtNum(start)}–${fmtNum(end)} of ${fmtNum(
                              pairsData?.pagination?.signals.filteredTotal ??
                                (pairsData?.totals.behavioralSignalsTotal || 0)
                            )} signals · ${fmtNum(pairsData?.totals.boardInterventionsTotal || 0)} board interventions`;
                          })()}
                    </span>
                  </h2>
                  <div className="trn-pager">
                    <button
                      type="button"
                      className="tf-btn is-quiet trn-btn-sm"
                      disabled={pairsLoading || signalsOffset <= 0}
                      onClick={() => setSignalsOffset((v) => Math.max(0, v - signalsPageSize))}
                    >
                      <ChevronLeft size={12} /> Prev
                    </button>
                    <button
                      type="button"
                      className="tf-btn is-quiet trn-btn-sm"
                      disabled={pairsLoading || !pairsData?.pagination?.signals.hasMore}
                      onClick={() =>
                        setSignalsOffset((v) => pairsData?.pagination?.signals.nextOffset ?? v + signalsPageSize)
                      }
                    >
                      Next <ChevronRight size={12} />
                    </button>
                    <select
                      aria-label="Signals page size"
                      className="tf-field trn-select"
                      value={signalsPageSize}
                      onChange={(e) => {
                        setSignalsPageSize(Number(e.target.value));
                        setSignalsOffset(0);
                      }}
                    >
                      <option value={24}>24 / page</option>
                      <option value={50}>50 / page</option>
                      <option value={100}>100 / page</option>
                    </select>
                  </div>
                </div>

                {!pairsLoading &&
                  (pairsData?.behavioralSignals || []).length === 0 &&
                  (pairsData?.boardInterventions || []).length === 0 && (
                    <div className="trn-card">
                      <p className="trn-hint">No behavioral signals or board interventions matched this filter.</p>
                    </div>
                  )}

                <div className="trn-ep-list">
                  {(pairsData?.boardInterventions || []).map((iv) => {
                    const isBusy = busyId === iv.pairId;
                    return (
                      <article key={iv.pairId} className="trn-ep-card">
                        <div className={`trn-row-top trn-prov-bar card-${familyOfProduct(iv.product)}`}>
                          <div className="trn-row-meta">
                            <strong>{getProductBrand(iv.product).label}</strong>
                            <span className="mono">{fmtDay(iv.tsUtc)}</span>
                            <State tone="is-brass">intervention · {iv.deliveryStage || iv.state}</State>
                            <State tone={labelGradeTone(iv.labelGrade)}>grade: {iv.labelGrade}</State>
                            <span className="mono">{iv.boardRepo}</span>
                            {iv.grade && (
                              <State tone={iv.grade.verdict === "drop" ? "is-crimson" : "is-jade"}>
                                {VERDICT_LABEL[iv.grade.verdict]}
                              </State>
                            )}
                          </div>
                          <div className="trn-row-actions">
                            <button
                              type="button"
                              className="tf-btn is-quiet trn-btn-sm"
                              disabled={isBusy}
                              onClick={() => void handleGradePair(iv, "versioned_skill")}
                            >
                              Skill
                            </button>
                            <button
                              type="button"
                              className="tf-btn is-quiet trn-btn-sm"
                              disabled={isBusy}
                              onClick={() => void handleGradePair(iv, "scoped_memory")}
                            >
                              Memory
                            </button>
                            <button
                              type="button"
                              className="tf-btn is-quiet trn-btn-sm"
                              disabled={isBusy}
                              onClick={() => void handleGradePair(iv, "eval_or_omit")}
                            >
                              Eval
                            </button>
                            <button
                              type="button"
                              className="tf-btn is-quiet trn-btn-sm"
                              disabled={isBusy}
                              onClick={() => void handleGradePair(iv, "drop")}
                            >
                              <X size={12} /> Drop
                            </button>
                          </div>
                        </div>
                        <div className="trn-pair-grid is-two">
                          <div className="trn-turn-box is-attempt1">
                            <div className="trn-pair-lbl mono">Anchored excerpt</div>
                            <p className="trn-pair-body is-expanded">
                              {iv.quotedExcerpt || "No quoted excerpt recorded."}
                            </p>
                          </div>
                          <div className="trn-turn-box is-intervention">
                            <div className="trn-pair-lbl mono">Board intervention ({iv.targetMode})</div>
                            <p className="trn-pair-body is-expanded">{iv.correctionText}</p>
                          </div>
                        </div>
                      </article>
                    );
                  })}

                  {(pairsData?.behavioralSignals || []).map((sig) => {
                    const isBusy = busyId === sig.pairId;
                    const expanded = Boolean(expandedPairs[sig.pairId]);
                    return (
                      <article key={sig.pairId} className="trn-ep-card">
                        <div className={`trn-row-top trn-prov-bar card-${familyOfProduct(sig.product)}`}>
                          <div className="trn-row-meta">
                            <strong>{getProductBrand(sig.product).label}</strong>
                            <span className="mono">{fmtDay(sig.tsUtc)}</span>
                            <State tone="is-brass">{sig.signalType}</State>
                            <State tone={labelGradeTone(sig.labelGrade)}>grade: {sig.labelGrade}</State>
                            <State tone={dataClassTone(sig.dataClass)}>{sig.dataClass}</State>
                            {sig.grade && (
                              <State tone={sig.grade.verdict === "drop" ? "is-crimson" : "is-jade"}>
                                {VERDICT_LABEL[sig.grade.verdict]}
                              </State>
                            )}
                          </div>
                          <div className="trn-row-actions">
                            <button
                              type="button"
                              className="tf-btn is-quiet trn-btn-sm"
                              disabled={isBusy}
                              onClick={() => void handleGradePair(sig, "versioned_skill")}
                            >
                              Skill
                            </button>
                            <button
                              type="button"
                              className="tf-btn is-quiet trn-btn-sm"
                              disabled={isBusy}
                              onClick={() => void handleGradePair(sig, "scoped_memory")}
                            >
                              Memory
                            </button>
                            <button
                              type="button"
                              className="tf-btn is-quiet trn-btn-sm"
                              disabled={isBusy}
                              onClick={() => void handleGradePair(sig, "eval_or_omit")}
                            >
                              Eval
                            </button>
                            <button
                              type="button"
                              className="tf-btn is-quiet trn-btn-sm"
                              disabled={isBusy}
                              onClick={() => void handleGradePair(sig, "drop")}
                            >
                              <X size={12} /> Drop
                            </button>
                          </div>
                        </div>
                        <div className="trn-pair-grid">
                          <div className="trn-turn-box is-attempt1">
                            <div className="trn-pair-lbl mono">Before signal</div>
                            <p className={`trn-pair-body ${expanded ? "is-expanded" : ""}`}>
                              {sig.rejectedTurn || "No preceding assistant turn recorded."}
                            </p>
                          </div>
                          <div className="trn-turn-box is-intervention">
                            <div className="trn-pair-lbl mono">Signal ({sig.signalType})</div>
                            <p className="trn-pair-body is-expanded">{sig.pushbackText}</p>
                          </div>
                          <div className="trn-turn-box is-attempt2">
                            <div className="trn-pair-lbl mono">Recovery turn</div>
                            <p className={`trn-pair-body ${expanded ? "is-expanded" : ""}`}>
                              {sig.chosenTurn || "No recovery turn recorded."}
                            </p>
                          </div>
                        </div>
                        <div className="trn-pair-foot">
                          <span className="trn-row-sub mono">
                            {sig.rule || sig.signalType} · {sig.sessionId}
                          </span>
                          <div className="trn-row-actions">
                            <button
                              type="button"
                              className="tf-btn trn-btn-sm"
                              onClick={() => setInspectedEpisode(sig)}
                            >
                              <Eye size={12} /> Inspect full episode
                            </button>
                            <button
                              type="button"
                              className="trn-quiet"
                              onClick={() =>
                                setExpandedPairs((prev) => ({ ...prev, [sig.pairId]: !prev[sig.pairId] }))
                              }
                            >
                              {expanded ? "Collapse" : "Expand"}
                            </button>
                          </div>
                        </div>
                      </article>
                    );
                  })}
                </div>
              </section>
            )}

            {/* Source 3: Verifiable Tasks (RLVR) */}
            {curateSource === "rlvr" && (
              <section className="trn-list-section" aria-label="Verifiable tool trajectories">
                <div className="trn-h">
                  <h2>
                    Verifiable coding tasks &amp; finding proofs (RLVR)
                    <span className="trn-count">
                      {pairsLoading
                        ? "Scanning tool runs and board findings..."
                        : (() => {
                            const cnt = pairsData?.rlvrTasks.length || 0;
                            const start = cnt > 0 ? (pairsData?.pagination?.rlvr.offset ?? rlvrOffset) + 1 : 0;
                            const end = (pairsData?.pagination?.rlvr.offset ?? rlvrOffset) + cnt;
                            return `${fmtNum(pairsData?.totals.verifiedFindingsTotal || 0)} board leads (mining only) · Showing ${fmtNum(
                              start
                            )}–${fmtNum(end)} of ${fmtNum(
                              pairsData?.pagination?.rlvr.filteredTotal ??
                                (nonAnthropicOnly
                                  ? pairsData?.totals.rlvrNonAnthropicTotal || 0
                                  : pairsData?.totals.rlvrPoolTotal || 0)
                            )} tool trajectories`;
                          })()}
                    </span>
                  </h2>
                  <div className="trn-pager">
                    <button
                      type="button"
                      className="tf-btn is-quiet trn-btn-sm"
                      disabled={pairsLoading || rlvrOffset <= 0}
                      onClick={() => setRlvrOffset((v) => Math.max(0, v - rlvrPageSize))}
                    >
                      <ChevronLeft size={12} /> Prev
                    </button>
                    <button
                      type="button"
                      className="tf-btn is-quiet trn-btn-sm"
                      disabled={pairsLoading || !pairsData?.pagination?.rlvr.hasMore}
                      onClick={() =>
                        setRlvrOffset((v) => pairsData?.pagination?.rlvr.nextOffset ?? v + rlvrPageSize)
                      }
                    >
                      Next <ChevronRight size={12} />
                    </button>
                    <select
                      aria-label="RLVR page size"
                      className="tf-field trn-select"
                      value={rlvrPageSize}
                      onChange={(e) => {
                        setRlvrPageSize(Number(e.target.value));
                        setRlvrOffset(0);
                      }}
                    >
                      <option value={24}>24 / page</option>
                      <option value={50}>50 / page</option>
                      <option value={100}>100 / page</option>
                    </select>
                  </div>
                </div>

                <div className="trn-ep-list">
                  {[...(pairsData?.verifiedFindingTasks || []), ...(pairsData?.rlvrTasks || [])].map((task) => {
                    const isBusy = busyId === task.pairId;
                    const expanded = Boolean(expandedPairs[task.pairId]);
                    return (
                      <article key={task.pairId} className="trn-ep-card">
                        <div className={`trn-row-top trn-prov-bar card-${familyOfProduct(task.product)}`}>
                          <div className="trn-row-meta">
                            <strong>{getProductBrand(task.product).label}</strong>
                            <span className="mono">{fmtDay(task.tsUtc)}</span>
                            {task.sourceKind === "board_finding" ? (
                              <span className="mono">
                                {task.boardRepo} · rev {task.revision ?? 0}
                              </span>
                            ) : (
                              <span className="mono">{task.toolCallsAfter} tool calls</span>
                            )}
                            <State tone={verificationTone(task.verificationStatus)}>
                              {verificationLabel(task.verificationStatus)}
                            </State>
                            <State tone={labelGradeTone(task.labelGrade)}>
                              grade: {task.labelGrade || "weak"}
                            </State>
                            <span className="mono">{task.verifierHint}</span>
                            {task.proofJoin && (
                              <span className="mono">
                                finding {task.proofJoin.boardRepo}/{task.proofJoin.findingKey} r
                                {task.proofJoin.revision}
                              </span>
                            )}
                            {task.gitBranch && <span className="mono">{task.gitBranch}</span>}
                            {task.decision3ABlocked && <State tone="is-idle">Private (Local + ZDR)</State>}
                            {task.grade && (
                              <State tone={task.grade.verdict === "drop" ? "is-crimson" : "is-jade"}>
                                {VERDICT_LABEL[task.grade.verdict]}
                              </State>
                            )}
                          </div>

                          <div className="trn-row-actions">
                            <button
                              type="button"
                              className={`tf-btn trn-btn-sm ${
                                task.grade?.verdict === "rlvr_verifiable" ? "is-primary" : ""
                              }`}
                              disabled={isBusy}
                              onClick={() => void handleGradePair(task, "rlvr_verifiable")}
                            >
                              <Check size={12} /> Keep RLVR
                            </button>
                            <button
                              type="button"
                              className="tf-btn is-quiet trn-btn-sm"
                              disabled={isBusy}
                              onClick={() => void handleGradePair(task, "versioned_skill")}
                            >
                              Skill
                            </button>
                            <button
                              type="button"
                              className="tf-btn is-quiet trn-btn-sm"
                              disabled={isBusy}
                              onClick={() => void handleGradePair(task, "drop")}
                            >
                              <X size={12} /> Drop
                            </button>
                          </div>
                        </div>

                        <div className="trn-pair-grid is-two">
                          <div className="trn-turn-box is-intervention">
                            <div className="trn-pair-lbl mono">
                              {task.sourceKind === "board_finding"
                                ? `Finding (${task.thread}/${task.findingKey})`
                                : "Task prompt"}
                            </div>
                            <p className={`trn-pair-body ${expanded ? "is-expanded" : ""}`}>{task.promptText}</p>
                          </div>
                          <div className="trn-turn-box is-attempt2">
                            <div className="trn-pair-lbl mono">
                              {verificationLabel(task.verificationStatus)} ({task.verifierHint})
                            </div>
                            <p className={`trn-pair-body ${expanded ? "is-expanded" : ""}`}>{task.verifiedReply}</p>
                          </div>
                        </div>

                        <div className="trn-pair-foot">
                          <span className="trn-row-sub mono">
                            {task.proofCommand
                              ? `proof (read-only): ${task.proofCommand.slice(0, 120)}`
                              : task.cwd || task.sessionId}
                          </span>
                          <div className="trn-row-actions">
                            {task.sourceKind !== "board_finding" && (
                              <button
                                type="button"
                                className="tf-btn trn-btn-sm"
                                onClick={() => setInspectedEpisode(task)}
                              >
                                <Eye size={12} /> Inspect full episode
                              </button>
                            )}
                            <button
                              type="button"
                              className="trn-quiet"
                              onClick={() =>
                                setExpandedPairs((prev) => ({ ...prev, [task.pairId]: !prev[task.pairId] }))
                              }
                            >
                              {expanded ? "Collapse" : "Expand"}
                            </button>
                          </div>
                        </div>
                      </article>
                    );
                  })}
                </div>
              </section>
            )}

            {/* Source 4: Benchmark Queue */}
            {curateSource === "benchmark" && (
              <section className="trn-list-section" aria-label="Benchmark holdout queue">
                <div className="trn-h">
                  <h2>
                    BenchmarkV1 Holdout Queue
                    <span className="trn-count">{fmtNum(queue.length)} frozen items</span>
                  </h2>
                </div>
                {queue.length === 0 && (
                  <div className="trn-card">
                    <p className="trn-hint">No cases in the holdout queue.</p>
                  </div>
                )}
                <div className="trn-ep-list">
                  {queue.map((item) => {
                    const selBucket = bucketOverrides[item.itemId] || item.adjudicatedBucket || item.recommendedBucket;
                    return (
                      <article key={item.itemId} className="trn-ep-card">
                        <div className={`trn-row-top trn-prov-bar card-${familyOfProduct(item.product)}`}>
                          <div className="trn-row-meta">
                            <strong>{getProductBrand(item.product).label}</strong>
                            <span className="mono">{fmtDay(item.tsUtc)}</span>
                            <span className="mono">{item.itemId.slice(0, 12)}</span>
                            <State tone={dataClassTone(item.dataClass)}>{item.dataClass}</State>
                            {item.decision3ABlocked && <State tone="is-idle">Private (Local + ZDR)</State>}
                            {item.adjudicationStatus !== "pending" && (
                              <State tone={item.adjudicationStatus === "approved" ? "is-jade" : "is-crimson"}>
                                {item.adjudicationStatus}
                              </State>
                            )}
                          </div>

                          <div className="trn-row-actions">
                            <select
                              aria-label={`Treatment for ${item.itemId}`}
                              className="tf-field trn-select"
                              value={selBucket}
                              onChange={(e) =>
                                setBucketOverrides((prev) => ({
                                  ...prev,
                                  [item.itemId]: e.target.value as EvidenceBucket,
                                }))
                              }
                            >
                              {data.evidenceBuckets.map((b) => (
                                <option key={b} value={b}>
                                  {BUCKET_META[b].label}
                                </option>
                              ))}
                            </select>
                            <button
                              type="button"
                              className="tf-btn trn-btn-sm"
                              disabled={busyId === item.itemId}
                              onClick={() => void handleAdjudicate(item, "approved")}
                            >
                              <Check size={12} /> Route
                            </button>
                            <button
                              type="button"
                              className="tf-btn is-quiet trn-btn-sm"
                              disabled={busyId === item.itemId}
                              onClick={() => void handleAdjudicate(item, "rejected")}
                            >
                              <X size={12} /> Omit
                            </button>
                            <button
                              type="button"
                              className="tf-btn is-quiet trn-btn-sm"
                              onClick={() => {
                                setTab("replay");
                                selectCase(item.itemId);
                              }}
                            >
                              <Play size={12} /> Replay
                            </button>
                          </div>
                        </div>

                        <p className="trn-row-text">{item.promptPreview}</p>
                        <p className="trn-row-sub">
                          {item.recommendedReason}
                          {item.validUntilUtc && (
                            <span className="num"> · Valid until {compactDate(item.validUntilUtc)}</span>
                          )}
                        </p>
                      </article>
                    );
                  })}
                </div>
              </section>
            )}
          </div>
        </div>
      )}

      {/* ================================================================ REPLAY */}
      {data && tab === "replay" && (
        <div
          className={`trn-replay ${replayStale ? "is-stale" : ""}`}
          id="trn-panel"
          role="tabpanel"
          aria-labelledby="trn-tab-replay"
          aria-busy={replayLoading}
        >
          <div className="trn-stack">
            {replayCases.length === 0 && <div className="tf-note">No cases in the replay queue.</div>}
            {replayCases.length > 0 && !replay && replayLoading && <div className="tf-note">Loading case</div>}
            {replayCases.length > 0 && !replay && replayError && (
              <div className="tf-note is-error" role="alert">
                {replayError}{" "}
                <button
                  type="button"
                  className="tf-link"
                  onClick={() => {
                    setReplayError(null);
                  }}
                >
                  Retry
                </button>
              </div>
            )}

            {replay && (
              <>
                <section className="trn-card trn-replay-case" aria-label="Decision replay prompt">
                  <div className="trn-replay-meta-row">
                    <div className={`trn-source card-${familyOfProduct(replay.meta.product)}`}>
                      <strong>{getProductBrand(replay.meta.product).label}</strong>
                      <span>{fmtDay(replay.meta.tsUtc)}</span>
                    </div>
                    <span className="trn-chip mono">{replay.meta.itemId.slice(0, 14)}</span>
                    <span className="trn-chip">
                      <span
                        className={`tf-dot ${candidates.length > 0 ? "is-jade" : "is-idle"}`}
                        aria-hidden="true"
                      />
                      {candidates.length > 0
                        ? `${candidates.length} recorded candidate${candidates.length === 1 ? "" : "s"}`
                        : "Holdout prompt only"}
                    </span>
                  </div>

                  <p className="trn-prompt">{replay.userPrompt}</p>

                  <div className="trn-inputs">
                    <span className="trn-anchor">
                      <Tip
                        title="System prompt"
                        detail={`${fmtNum(replay.systemPromptChars)} characters. Edit replay inputs`}
                      >
                        <button
                          type="button"
                          className="tf-pill"
                          data-trn-pop="inputs"
                          aria-haspopup="dialog"
                          aria-expanded={openPop === "inputs"}
                          aria-label={`System prompt, ${replay.systemPromptChars} characters. Open replay inputs`}
                          onClick={() => togglePop("inputs")}
                        >
                          <span aria-hidden="true">≡</span> {fmtNum(replay.systemPromptChars)} chars
                        </button>
                      </Tip>
                      <Popover id="inputs" open={openPop === "inputs"} onClose={closePop} label="Replay inputs">
                        <div className="trn-pop-head">
                          <div className="tf-popover-title">Replay inputs</div>
                          <button
                            type="button"
                            className="tf-iconbtn"
                            onClick={closePop}
                            aria-label="Close replay inputs"
                          >
                            <X size={14} />
                          </button>
                        </div>
                        <div className="trn-pop-stack">
                          <label className="trn-label">
                            <span>
                              System prompt, <span className="num">{fmtNum(systemPrompt.length)}</span> characters
                            </span>
                            <textarea
                              className="tf-field"
                              rows={6}
                              data-autofocus
                              value={systemPrompt}
                              onChange={(e) => setSystemPrompt(e.target.value)}
                            />
                          </label>
                          <label className="trn-check">
                            <input
                              type="checkbox"
                              checked={cloudSafeOnly}
                              onChange={(e) => setCloudSafeOnly(e.target.checked)}
                            />
                            <span>cloudSafe retrieval only</span>
                          </label>
                          <label className="trn-label">
                            <span>Case</span>
                            <select
                              className="tf-field"
                              value={replayItemId}
                              onChange={(e) => selectCase(e.target.value)}
                            >
                              {replayCases.map((q, i) => (
                                <option key={q.itemId} value={q.itemId}>
                                  {i + 1}. {q.hasRecordedCandidates ? "★ " : ""}
                                  {q.itemId.slice(0, 10)} · {q.product} · {q.promptPreview.slice(0, 58)}
                                </option>
                              ))}
                            </select>
                          </label>
                          <div className="trn-actions" style={{ marginTop: 0 }}>
                            <button
                              type="button"
                              className={`tf-btn ${inputsDirty ? "is-primary" : ""}`}
                              disabled={replayLoading}
                              onClick={handleUpdateInputs}
                            >
                              Update replay inputs
                            </button>
                            {inputsDirty && <span className="trn-hint">Edits pending</span>}
                          </div>
                          <p className="trn-hint">
                            Candidates are recordings from past eval runs. Updating rebuilds the system prompt,
                            retrieval, and raw messages shown for this case.
                          </p>
                          <dl className="tf-kv">
                            <dt>Case id</dt>
                            <dd className="mono">{replay.meta.itemId}</dd>
                            <dt>Screening</dt>
                            <dd>
                              <State tone={replay.cloudSafeScreen.cloudSafeEligible ? "is-jade" : "is-brass"}>
                                {replay.cloudSafeScreen.dataClass || "Unknown"}
                              </State>
                            </dd>
                            <dt>Treatment</dt>
                            <dd>
                              {BUCKET_META[replay.recommendedTreatment.bucket]?.label ||
                                replay.recommendedTreatment.bucket}
                            </dd>
                          </dl>
                        </div>
                      </Popover>
                    </span>

                    <span className="trn-anchor">
                      <Tip
                        title="Retrieved examples"
                        detail={`${replay.retrievalHits.length} from BM25 over the train split`}
                      >
                        <button
                          type="button"
                          className="tf-pill"
                          data-trn-pop="hits"
                          aria-haspopup="dialog"
                          aria-expanded={openPop === "hits"}
                          aria-label={`Retrieved examples, ${replay.retrievalHits.length}`}
                          onClick={() => togglePop("hits")}
                        >
                          <span className="trn-bm25" aria-hidden="true">
                            {[0, 1, 2].map((i) => {
                              const score = replay.retrievalHits[i]?.bm25Score;
                              return (
                                <i
                                  key={i}
                                  style={{
                                    height:
                                      score != null && hitMax > 0 ? Math.max(3, Math.round((12 * score) / hitMax)) : 3,
                                  }}
                                />
                              );
                            })}
                          </span>
                          {replay.retrievalHits.length} BM25 hits
                        </button>
                      </Tip>
                      <Popover
                        id="hits"
                        open={openPop === "hits"}
                        onClose={closePop}
                        label="Retrieved examples"
                        className="is-wide"
                      >
                        <div className="trn-pop-head">
                          <div className="tf-popover-title">Retrieved examples</div>
                          <button
                            type="button"
                            className="tf-iconbtn"
                            onClick={closePop}
                            aria-label="Close retrieved examples"
                          >
                            <X size={14} />
                          </button>
                        </div>
                        {replay.retrievalHits.length === 0 && <p className="trn-hint">No examples retrieved.</p>}
                        {replay.retrievalHits.map((h, i) => (
                          <div key={i} className={`trn-hit card-${familyOfProduct(h.product)}`}>
                            <div className="trn-hit-head">
                              <span>
                                <strong>{getProductBrand(h.product).label}</strong> · {fmtDay(h.tsUtc)}
                              </span>
                              <span>BM25 {h.bm25Score}</span>
                            </div>
                            <p>{h.promptPreview}</p>
                            {h.replyPreview && <p className="is-reply">{h.replyPreview}</p>}
                          </div>
                        ))}
                        {replay.retrievalHits.some(
                          (h) => h.promptPreview.length >= HIT_PREVIEW_CHARS || h.replyPreview.length >= HIT_PREVIEW_CHARS
                        ) && (
                          <p className="trn-hint" style={{ marginTop: 12 }}>
                            Showing the first {HIT_PREVIEW_CHARS} characters of each example.{" "}
                            <button
                              type="button"
                              className="tf-link trn-hint"
                              data-trn-pop="raw"
                              onClick={() => setOpenPop("raw")}
                            >
                              Raw messages JSON
                            </button>{" "}
                            holds the full text sent to the model.
                          </p>
                        )}
                      </Popover>
                    </span>

                    <span className="trn-anchor">
                      <Tip title="Raw messages JSON" detail="The exact messages rebuilt for this case">
                        <button
                          type="button"
                          className="tf-pill"
                          data-trn-pop="raw"
                          aria-haspopup="dialog"
                          aria-expanded={openPop === "raw"}
                          aria-label="Raw messages JSON"
                          onClick={() => togglePop("raw")}
                        >
                          <span aria-hidden="true">&lt;/&gt;</span> Raw JSON
                        </button>
                      </Tip>
                      <Popover
                        id="raw"
                        open={openPop === "raw"}
                        onClose={closePop}
                        label="Raw messages JSON"
                        className="is-wide"
                      >
                        <div className="trn-pop-head">
                          <div className="tf-popover-title">Raw messages JSON</div>
                          <span className="trn-row-actions">
                            <button
                              type="button"
                              className="tf-btn trn-btn-sm"
                              onClick={() => handleCopy("raw-json", rawJsonText)}
                            >
                              <Copy size={12} /> {copiedId === "raw-json" ? "Copied" : "Copy"}
                            </button>
                            <button
                              type="button"
                              className="tf-iconbtn"
                              onClick={closePop}
                              aria-label="Close raw messages JSON"
                            >
                              <X size={14} />
                            </button>
                          </span>
                        </div>
                        <pre className="trn-pre">{rawJsonText}</pre>
                      </Popover>
                    </span>

                    {replayLoading && <span className="trn-hint">Updating...</span>}
                    {replayError && (
                      <span className="trn-state" role="alert">
                        <span className="tf-dot is-crimson" aria-hidden="true" />
                        {replayError}
                      </span>
                    )}
                  </div>
                </section>

                <div className="trn-cols">
                  {candidates.length === 0 && (
                    <div className="trn-cand-card">
                      <p className="trn-hint">
                        No recorded model outputs for this holdout item yet. Step to a starred case (★) to compare
                        recorded Qwen4-35B-A3B outputs side by side.
                      </p>
                    </div>
                  )}

                  {candidates.map((cand, i) => {
                    const words = typeof cand.scores?.words === "number" ? (cand.scores.words as number) : null;
                    return (
                      <article key={cand.id} className="trn-cand-card" aria-label={cand.label}>
                        <div className="trn-cand-head">
                          <div className="trn-cand-top">
                            <span
                              className="trn-cand-name"
                              title={`${cand.label} · ${cand.backend} · ${cand.model}${
                                cand.adapterPath ? ` · adapter ${cand.adapterPath}` : ""
                              }`}
                            >
                              {candidateNames[i]}
                            </span>
                            <CheckDots scores={cand.scores} />
                          </div>
                          <div className="trn-bars">
                            <BarRow
                              value={cand.latencySec}
                              max={maxLatency}
                              text={cand.latencySec != null ? `${cand.latencySec.toFixed(2)}s` : "Latency unknown"}
                              label="Latency"
                            />
                            <BarRow
                              value={words}
                              max={maxWords}
                              text={words != null ? `${fmtNum(words)} words` : "Words unknown"}
                              label="Words"
                            />
                          </div>
                        </div>
                        <div className="trn-cand-body" tabIndex={0}>
                          {cand.output}
                          {cand.isPreview && (
                            <p className="trn-hint" style={{ marginTop: 12 }}>
                              Stored {cand.previewMaxChars || 400}-char preview from evaluation run
                              {words != null ? ` (full output scored at ${fmtNum(words)} words)` : ""}.
                            </p>
                          )}
                        </div>
                      </article>
                    );
                  })}

                  {outcomeVisible ? (
                    <article className="trn-cand-card trn-outcome" aria-label="Historical outcome">
                      <div className="trn-cand-head">
                        <div className="trn-cand-top">
                          <span className="trn-cand-name">Historical outcome</span>
                          <span className="trn-row-actions">
                            <CheckDots scores={outcomeScores} />
                            <Tip title="Hide outcome">
                              <button
                                type="button"
                                className="tf-iconbtn"
                                onClick={() => setOutcomeShown(false)}
                                aria-label="Hide historical outcome"
                              >
                                <EyeOff size={14} />
                              </button>
                            </Tip>
                          </span>
                        </div>
                        <div className="trn-bars">
                          <div className="trn-bar-row" aria-hidden="true" />
                          <BarRow
                            value={outcomeWords}
                            max={maxWords}
                            text={outcomeWords != null ? `${fmtNum(outcomeWords)} words` : "Words unknown"}
                            label="Words"
                          />
                        </div>
                      </div>
                      <div className="trn-cand-body" tabIndex={0}>
                        {outcomeText || "No recorded outcome for this case."}
                      </div>
                    </article>
                  ) : (
                    <button
                      type="button"
                      className="trn-reveal tf-hatch"
                      onClick={handleReveal}
                      disabled={replayLoading}
                      aria-label="Reveal historical outcome"
                    >
                      <Eye size={16} strokeWidth={1.7} aria-hidden="true" />
                      <span>Reveal outcome</span>
                    </button>
                  )}
                </div>

                <section className="trn-card" aria-label="Local checkpoint replay">
                  <div className="trn-card-head">
                    <div>
                      <h2>
                        Local Checkpoint Replay
                        <span className="trn-count">
                          {fmtNum((data.checkpointReplays || []).length)} recorded
                        </span>
                      </h2>
                      <p className="trn-card-sub">
                        Loopback-only execution with strict truncate=false and shift=false integrity guards.
                      </p>
                    </div>
                  </div>
                  <div className="trn-ckpt-bar">
                    <select
                      aria-label="Checkpoint version"
                      className="tf-field trn-select"
                      value={ckptId}
                      onChange={(e) => {
                        const vid = e.target.value;
                        setCkptId(vid);
                        const match = data.agentVersions.find((v) => v.versionId === vid);
                        if (match) setCkptModel(match.baseModel);
                      }}
                    >
                      {data.agentVersions.map((v) => (
                        <option key={v.versionId} value={v.versionId}>
                          {v.versionId} ({v.status})
                        </option>
                      ))}
                    </select>
                    <input
                      type="text"
                      aria-label="Loopback endpoint URL"
                      className="tf-field"
                      value={ckptEndpoint}
                      onChange={(e) => setCkptEndpoint(e.target.value)}
                      placeholder="http://127.0.0.1:11434/api/chat"
                    />
                    <input
                      type="text"
                      aria-label="Local model name"
                      className="tf-field"
                      value={ckptModel}
                      onChange={(e) => setCkptModel(e.target.value)}
                      placeholder="Model or checkpoint tag"
                    />
                    <div className="trn-row-actions">
                      <button
                        type="button"
                        className="tf-btn is-quiet trn-btn-sm"
                        disabled={ckptBusy}
                        onClick={() => void handleRunCheckpointReplay(true)}
                      >
                        Dry run
                      </button>
                      <button
                        type="button"
                        className="tf-btn is-primary trn-btn-sm"
                        disabled={ckptBusy}
                        onClick={() => void handleRunCheckpointReplay(false)}
                      >
                        <Play size={12} /> Replay checkpoint
                      </button>
                      <button
                        type="button"
                        className="tf-btn is-quiet trn-btn-sm"
                        onClick={() =>
                          handleCopy(
                            "teamup-local-cmd",
                            `teamup ask local --local-url ${ckptEndpoint} --model ${
                              ckptModel || ckptId || "local-checkpoint"
                            } --checkpoint-id ${ckptId || "local-checkpoint"} --brief BRIEF.md`
                          )
                        }
                      >
                        {copiedId === "teamup-local-cmd" ? <Check size={12} /> : <Copy size={12} />}
                        {copiedId === "teamup-local-cmd" ? "Copied" : "Copy teamup cmd"}
                      </button>
                    </div>
                  </div>

                  {(latestCkptRun || (data.checkpointReplays && data.checkpointReplays.length > 0)) && (
                    <div className="trn-tablewrap" style={{ marginTop: 12 }}>
                      <table className="tf-table">
                        <thead>
                          <tr>
                            <th>Replay run</th>
                            <th>Source</th>
                            <th className="r">Cases</th>
                            <th className="r">Overflow</th>
                            <th className="r">House style</th>
                            <th>Guard</th>
                          </tr>
                        </thead>
                        <tbody>
                          {(data.checkpointReplays || (latestCkptRun ? [latestCkptRun] : []))
                            .slice(0, 5)
                            .map((run) => (
                              <tr key={run.replayRunId}>
                                <td>
                                  <span className="trn-cell-main mono">{run.checkpointId}</span>
                                  <span className="trn-cell-sub">
                                    {run.modelName} · {fmtDay(run.createdAtUtc)}
                                  </span>
                                </td>
                                <td className="mono">{run.sourceKind}</td>
                                <td className="r num">
                                  {fmtNum(run.casesOk)} / {fmtNum(run.casesTotal)}
                                </td>
                                <td className="r num">{fmtNum(run.casesOverflow)}</td>
                                <td className="r num">{fmtPct(run.houseStylePassRate)}</td>
                                <td className="mono">
                                  {run.truncateDisabled && run.shiftDisabled
                                    ? "truncate=false shift=false"
                                    : "unchecked"}
                                </td>
                              </tr>
                            ))}
                        </tbody>
                      </table>
                    </div>
                  )}
                </section>
              </>
            )}
          </div>
        </div>
      )}

      {/* ================================================================ VERSIONS */}
      {data && tab === "versions" && (
        <div className="trn-body" id="trn-panel" role="tabpanel" aria-labelledby="trn-tab-versions">
          <div className="trn-stack">
            {/* Hero Release Summary */}
            <section className="trn-kpi-grid is-three" aria-label="Active release summary">
              <div className="trn-kpi-card">
                <div className="trn-kpi-k">Active Release</div>
                <div className="trn-kpi-v is-sm">{activeVersion?.label || "None active"}</div>
                <p className="trn-kpi-sub mono">{activeVersion?.baseModel || "—"}</p>
              </div>

              <div className="trn-kpi-card">
                <div className="trn-kpi-k">Memory Baseline vs Retention</div>
                <div className="trn-kpi-v num">{fmtPct(activeVersion?.candidatePass)}</div>
                <div className="trn-kpi-bar-row">
                  <InlineMeter value={activeVersion?.candidatePass} tone="jade" />
                  <span className="trn-chip is-jade num">
                    GSM8K {fmtPct(activeVersion?.retentionGsm8k)}
                  </span>
                </div>
              </div>

              <div className="trn-kpi-card">
                <div className="trn-kpi-k">Candidate Readiness</div>
                <div className="trn-kpi-v num">{fmtNum(promotableCount)} promotable</div>
                <p className="trn-kpi-sub">
                  {smokeCount > 0
                    ? `${fmtNum(smokeCount)} 2-step smoke checkpoints guarded by CanaryGate`
                    : "All candidates pass baseline checks"}
                </p>
              </div>
            </section>

            {/* Versions Registry Card */}
            <section className="trn-card" aria-label="Registered model versions">
              <div className="trn-card-head">
                <div>
                  <h2>
                    Model Versions
                    <span className="trn-count">{fmtNum(data.agentVersions.length)}</span>
                  </h2>
                  <p className="trn-card-sub">
                    CanaryGate blocks promotion unless a candidate beats memory-only baseline and keeps GSM8K &gt;= 90%.
                  </p>
                </div>
                {data.activeRelease?.previousVersionId && (
                  <button
                    type="button"
                    className="tf-btn trn-btn-sm"
                    disabled={busyId === "rollback"}
                    onClick={() => void handleRollback()}
                  >
                    <RotateCcw size={12} /> Roll back to {data.activeRelease.previousVersionId}
                  </button>
                )}
              </div>

              <div className="trn-tablewrap">
                <table className="tf-table">
                  <thead>
                    <tr>
                      <th>Version</th>
                      <th>Base model</th>
                      <th className="r">Baseline</th>
                      <th className="r">Candidate</th>
                      <th className="r">Delta</th>
                      <th className="r">GSM8K</th>
                      <th>Status</th>
                      <th className="r">Action</th>
                    </tr>
                  </thead>
                  <tbody>
                    {data.agentVersions.map((ver) => {
                      const delta =
                        ver.deltaVsBaseline ??
                        (ver.candidatePass != null && ver.memoryBaselinePass != null
                          ? ver.candidatePass - ver.memoryBaselinePass
                          : null);
                      const isBlocked = Boolean(ver.blockReasons && ver.blockReasons.length > 0);
                      return (
                        <tr key={ver.versionId} className={ver.isSmokeRun ? "is-smoke-row" : ""}>
                          <td>
                            <div className="trn-ver-main">
                              <span className="trn-cell-main">{ver.label}</span>
                              {ver.isSmokeRun && (
                                <span className="trn-chip is-brass mono">
                                  Smoke{ver.steps ? ` · ${ver.steps} steps` : ""}
                                </span>
                              )}
                            </div>
                            <span className="trn-cell-sub">
                              {ver.versionId} · {ver.checkpointKind}
                            </span>
                          </td>
                          <td className="mono">{ver.baseModel}</td>
                          <td className="r num">{fmtPct(ver.memoryBaselinePass)}</td>
                          <td className="r num">{fmtPct(ver.candidatePass)}</td>
                          <td className="r">
                            {delta == null ? (
                              <span className="trn-chip mono">n/a</span>
                            ) : (
                              <span
                                className={`trn-chip num ${
                                  delta > 0.0005 ? "is-jade" : delta < -0.0005 ? "is-crimson" : ""
                                }`}
                              >
                                {delta > 0 ? "+" : ""}
                                {(delta * 100).toFixed(1)}%
                              </span>
                            )}
                          </td>
                          <td className="r num">{fmtPct(ver.retentionGsm8k)}</td>
                          <td>
                            <State
                              tone={
                                ver.status === "active"
                                  ? "is-jade"
                                  : ver.isSmokeRun || ver.status === "rolled_back"
                                    ? "is-brass"
                                    : "is-idle"
                              }
                            >
                              {ver.status === "active"
                                ? "Active"
                                : ver.isSmokeRun
                                  ? "Smoke run"
                                  : ver.status}
                            </State>
                          </td>
                          <td className="r">
                            {ver.status === "active" ? (
                              <span className="trn-chip is-jade">Live</span>
                            ) : (
                              <Tip
                                title={isBlocked ? "CanaryGate blocked" : "Promote release"}
                                detail={
                                  isBlocked && ver.blockReasons
                                    ? ver.blockReasons.join(" · ")
                                    : "Passes eval and retention gates. Click to swap release pointer atomically."
                                }
                              >
                                <button
                                  type="button"
                                  className={`tf-btn trn-btn-sm ${isBlocked ? "is-quiet" : "is-primary"}`}
                                  disabled={busyId === ver.versionId}
                                  onClick={() => void handlePromote(ver.versionId)}
                                >
                                  {isBlocked ? (
                                    <>
                                      <ShieldAlert size={12} /> Guarded
                                    </>
                                  ) : (
                                    "Promote"
                                  )}
                                </button>
                              </Tip>
                            )}
                          </td>
                        </tr>
                      );
                    })}
                  </tbody>
                </table>
              </div>
            </section>

            {/* Local Checkpoints Card */}
            <section className="trn-card" aria-label="Local checkpoints">
              <div className="trn-card-head">
                <div>
                  <h2>
                    Local Checkpoints
                    <span className="trn-count">{fmtNum(data.covenantCheckpoints.length)}</span>
                  </h2>
                  <p className="trn-card-sub">
                    On-disk MLX adapters from covenantClose runs, bridgeable to mlx_lm adapter format.
                  </p>
                </div>
              </div>
              <div className="trn-tablewrap">
                <table className="tf-table">
                  <thead>
                    <tr>
                      <th>Run</th>
                      <th className="r">Size</th>
                      <th className="r">Steps</th>
                      <th className="r">Reward</th>
                      <th className="r">Peak RAM</th>
                      <th className="r">GSM8K</th>
                      <th className="r">Action</th>
                    </tr>
                  </thead>
                  <tbody>
                    {data.covenantCheckpoints.map((ck) => (
                      <tr key={ck.runId}>
                        <td>
                          <div className="trn-ver-main">
                            <span className="trn-cell-main mono">{ck.runId}</span>
                            {ck.steps <= 5 && <span className="trn-chip is-brass mono">Smoke</span>}
                          </div>
                          <span className="trn-cell-sub">
                            {ck.model} · rank {ck.loraRank ?? "Unknown"}
                          </span>
                        </td>
                        <td className="r num">{fmtBytes(ck.weightsBytes)}</td>
                        <td className="r num">{fmtNum(ck.steps)}</td>
                        <td className="r num">
                          {ck.lastMeanReward != null ? ck.lastMeanReward.toFixed(3) : "Unknown"}
                        </td>
                        <td className="r num">{ck.peakMemGb != null ? `${ck.peakMemGb} GB` : "Unknown"}</td>
                        <td className="r num">{fmtPct(ck.gsm8kAccuracy)}</td>
                        <td className="r">
                          <button
                            type="button"
                            className="tf-btn trn-btn-sm"
                            disabled={busyId === `norm-${ck.runId}`}
                            onClick={() => void handleNormalizeAdapter(ck.runId)}
                          >
                            <Wrench size={12} /> Bridge to mlx_lm
                          </button>
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </section>

            {/* Evaluation Runs Card */}
            <section className="trn-card" aria-label="Evaluation runs">
              <div className="trn-card-head">
                <div>
                  <h2>
                    Evaluation Runs
                    <span className="trn-count">
                      {fmtNum(modelEvalRuns.length)} model · {fmtNum(data.evalRuns.length - modelEvalRuns.length)}{" "}
                      reference
                    </span>
                  </h2>
                  <p className="trn-card-sub">
                    Recorded benchmarkV1 scoring snapshots. Filter to hide repeated historicalReference baselines.
                  </p>
                </div>
                <div className="trn-seg" role="group" aria-label="Evaluation run filter">
                  <button
                    type="button"
                    aria-pressed={evalRunFilter === "models"}
                    onClick={() => setEvalRunFilter("models")}
                  >
                    Model runs <span className="trn-seg-num num">{fmtNum(modelEvalRuns.length)}</span>
                  </button>
                  <button
                    type="button"
                    aria-pressed={evalRunFilter === "all"}
                    onClick={() => setEvalRunFilter("all")}
                  >
                    All runs <span className="trn-seg-num num">{fmtNum(data.evalRuns.length)}</span>
                  </button>
                </div>
              </div>
              <div className="trn-tablewrap">
                <table className="tf-table">
                  <thead>
                    <tr>
                      <th>Model &amp; Timestamp</th>
                      <th>Scope</th>
                      <th className="r">Cases</th>
                      <th className="r">All pass</th>
                      <th className="r">Em dash</th>
                      <th className="r">List length</th>
                      <th className="r">Latency</th>
                    </tr>
                  </thead>
                  <tbody>
                    {visibleEvalRuns.map((run) => {
                      const isRef = run.backend === "reference";
                      return (
                        <tr key={run.runFile}>
                          <td>
                            <div className="trn-ver-main">
                              <span className="trn-cell-main mono" title={run.model}>
                                {run.model.split("/").pop() || run.model}
                              </span>
                              {isRef && <span className="trn-chip mono">Reference</span>}
                            </div>
                            <span className="trn-cell-sub">
                              {fmtDayTimeUtc(run.evaluatedAtUtc)} · {run.backend} · {run.retrieval}
                            </span>
                          </td>
                          <td>
                            <span className={`trn-chip mono ${run.cloudSafeOnly ? "is-jade" : ""}`}>
                              {run.cloudSafeOnly ? "cloudSafe" : "local"}
                            </span>
                          </td>
                          <td className="r num">{fmtNum(run.evaluatedCount)}</td>
                          <td className="r">
                            <InlineMeter
                              value={run.passRates.houseStyleAllPass}
                              tone={
                                (run.passRates.houseStyleAllPass ?? 0) >= 0.75
                                  ? "jade"
                                  : (run.passRates.houseStyleAllPass ?? 0) >= 0.5
                                    ? "brass"
                                    : "crimson"
                              }
                            />
                          </td>
                          <td className="r num">{fmtPct(run.passRates.noEmDash)}</td>
                          <td className="r num">{fmtPct(run.passRates.listsAtMostFive)}</td>
                          <td className="r num">
                            {run.avgLatencySec != null ? `${run.avgLatencySec.toFixed(2)}s` : "Unknown"}
                          </td>
                        </tr>
                      );
                    })}
                  </tbody>
                </table>
              </div>
            </section>
          </div>
        </div>
      )}

      {/* ================================================================ RECIPES */}
      {data && tab === "recipes" && (
        <div className="trn-body" id="trn-panel" role="tabpanel" aria-labelledby="trn-tab-recipes">
          <div className="trn-two">
            <div className="trn-col-stack">
              {/* Cloud ZDR Recipes (Primary Checkpoint 1 & 2) */}
              {cloudRecipes.length > 0 && (
                <section className="trn-card" aria-label="Cloud ZDR training recipes">
                  <div className="trn-card-head">
                    <div>
                      <h2>
                        <Cloud size={14} strokeWidth={1.8} />
                        Cloud ZDR Recipes (Tinker)
                        <span className="trn-count">{fmtNum(cloudRecipes.length)}</span>
                      </h2>
                      <p className="trn-card-sub">
                        Primary full-depth 32K multi-turn distillation and Harbor RLVR on native Qwen4 / Qwen3.8.
                      </p>
                    </div>
                  </div>
                  <div className="trn-subcards">
                    {cloudRecipes.map((rec) => (
                      <div key={rec.id} className="trn-subcard">
                        <div className="trn-row-top">
                          <div className="trn-row-meta">
                            <strong>{rec.name}</strong>
                            <span className="trn-chip is-zdr mono">{rec.mode}</span>
                            <span className="trn-chip mono">{rec.model}</span>
                            <State tone={rec.available ? "is-jade" : "is-brass"}>
                              {rec.available ? "SDK ready" : "Setup needed"}
                            </State>
                          </div>
                          <button
                            type="button"
                            className="tf-btn trn-btn-sm"
                            onClick={() => handleCopy(rec.id, rec.cliCommand)}
                          >
                            {copiedId === rec.id ? <Check size={12} /> : <Copy size={12} />}
                            {copiedId === rec.id ? "Copied" : "Copy command"}
                          </button>
                        </div>
                        {rec.summary && <p className="trn-recipe-desc">{rec.summary}</p>}
                        {rec.hardwareNote && <p className="trn-row-sub mono">{rec.hardwareNote}</p>}
                        <code className="trn-cmd-box">{rec.cliCommand}</code>
                      </div>
                    ))}
                  </div>
                </section>
              )}

              {/* Local M5 Max Recipes */}
              <section className="trn-card" aria-label="Local M5 Max recipes">
                <div className="trn-card-head">
                  <div>
                    <h2>
                      <Cpu size={14} strokeWidth={1.8} />
                      Local M5 Max Recipes (MLX)
                      <span className="trn-count">{fmtNum(localRecipes.length)}</span>
                    </h2>
                    <p className="trn-card-sub">
                      Fast local 19.8 tok/s inference, 32-row sanity checks, and adapter conversion parity tests.
                    </p>
                  </div>
                </div>
                <div className="trn-subcards">
                  {localRecipes.map((rec) => (
                    <div key={rec.id} className="trn-subcard">
                      <div className="trn-row-top">
                        <div className="trn-row-meta">
                          <strong>{rec.name}</strong>
                          <span className="trn-chip mono">{rec.mode}</span>
                          <span className="trn-chip mono">{rec.model}</span>
                          <State tone={rec.available ? "is-jade" : "is-brass"}>
                            {rec.available ? "Available" : "Not found"}
                          </State>
                        </div>
                        <button
                          type="button"
                          className="tf-btn trn-btn-sm"
                          onClick={() => handleCopy(rec.id, rec.cliCommand)}
                        >
                          {copiedId === rec.id ? <Check size={12} /> : <Copy size={12} />}
                          {copiedId === rec.id ? "Copied" : "Copy command"}
                        </button>
                      </div>
                      {rec.summary && <p className="trn-recipe-desc">{rec.summary}</p>}
                      {rec.hardwareNote && <p className="trn-row-sub mono">{rec.hardwareNote}</p>}
                      <code className="trn-cmd-box">{rec.cliCommand}</code>
                    </div>
                  ))}
                </div>
              </section>

              {/* Verifier Packs */}
              <section className="trn-card" aria-label="Verifiers">
                <div className="trn-card-head">
                  <div>
                    <h2>
                      Verifier Packs
                      <span className="trn-count">{fmtNum(data.verifierPacks.length)}</span>
                    </h2>
                    <p className="trn-card-sub">Deterministic Python, Harbor milestone, and chronological holdout checks.</p>
                  </div>
                </div>
                <div className="trn-subcards">
                  {data.verifierPacks.map((pk) => (
                    <div key={pk.id} className="trn-subcard">
                      <div className="trn-row-top">
                        <div className="trn-row-meta">
                          <strong>{pk.name}</strong>
                          <span className="trn-chip">{pk.category}</span>
                          <span className="trn-chip mono">{pk.verifierType}</span>
                        </div>
                        <button
                          type="button"
                          className="tf-btn trn-btn-sm"
                          onClick={() => handleCopy(pk.id, pk.cliCommand)}
                        >
                          {copiedId === pk.id ? <Check size={12} /> : <Copy size={12} />}
                          {copiedId === pk.id ? "Copied" : "Copy command"}
                        </button>
                      </div>
                      <div className="trn-check-pills">
                        {pk.checks.map((c) => (
                          <span key={c} className="trn-chip mono">
                            {c}
                          </span>
                        ))}
                      </div>
                      <code className="trn-cmd-box">{pk.cliCommand}</code>
                    </div>
                  ))}
                </div>
              </section>
            </div>

            {/* Right Column: Local Models Inventory with Trainable LLM vs Utility Filter */}
            <section className="trn-card" aria-label="Local models inventory">
              <div className="trn-card-head">
                <div>
                  <h2>
                    Local Models
                    <span className="trn-count">
                      {fmtNum(trainableLocalModels.length)} LLMs · {fmtNum(utilityLocalModels.length)} utilities
                    </span>
                  </h2>
                  <p className="trn-card-sub">
                    Audio, OCR, TTS, and template caches are separated from trainable chat and coding models.
                  </p>
                </div>
              </div>

              <div className="trn-seg trn-seg-full" role="group" aria-label="Local model filter">
                <button
                  type="button"
                  aria-pressed={localModelFilter === "llm"}
                  onClick={() => setLocalModelFilter("llm")}
                >
                  Trainable LLMs <span className="trn-seg-num num">{fmtNum(trainableLocalModels.length)}</span>
                </button>
                <button
                  type="button"
                  aria-pressed={localModelFilter === "utility"}
                  onClick={() => setLocalModelFilter("utility")}
                >
                  Utilities <span className="trn-seg-num num">{fmtNum(utilityLocalModels.length)}</span>
                </button>
                <button
                  type="button"
                  aria-pressed={localModelFilter === "all"}
                  onClick={() => setLocalModelFilter("all")}
                >
                  All <span className="trn-seg-num num">{fmtNum(data.localModels.length)}</span>
                </button>
              </div>

              <div className="trn-tablewrap" style={{ marginTop: 12 }}>
                <table className="tf-table">
                  <thead>
                    <tr>
                      <th>Model</th>
                      <th className="r">State</th>
                    </tr>
                  </thead>
                  <tbody>
                    {visibleLocalModels.map((m) => (
                      <tr key={m.path}>
                        <td title={m.path}>
                          <span className="trn-cell-main mono">{m.name}</span>
                          <span className="trn-cell-sub">
                            {m.roleLabel || "Trainable LLM"} · {m.source}
                          </span>
                        </td>
                        <td className="r">
                          <State tone={m.mlxReady ? "is-jade" : "is-idle"}>
                            {m.mlxReady ? "MLX ready" : "Cached"}
                          </State>
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </section>
          </div>
        </div>
      )}

      {/* ================================================================ CLOUD RLVR */}
      {data && tab === "rlvr" && (
        <div className="trn-body" id="trn-panel" role="tabpanel" aria-labelledby="trn-tab-rlvr">
          <RlvrStudioTab onStatusNotice={setStatusNotice} />
        </div>
      )}

      {inspectedEpisode && (
        <StudioEpisodeDrawer
          item={inspectedEpisode}
          busy={busyId === inspectedEpisode.pairId}
          onClose={() => setInspectedEpisode(null)}
          onGrade={async (it, verdict) => {
            await handleGradePair(it, verdict);
          }}
        />
      )}
    </div>
  );
};
