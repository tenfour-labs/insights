import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  ArrowLeft,
  CheckCircle2,
  Copy,
  FileText,
  FlaskConical,
  Lock,
  Pencil,
  Play,
  Plus,
  RotateCcw,
  Save,
  Sparkles,
  Terminal,
  XCircle,
} from "lucide-react";
import {
  fetchWorkbenchOverview,
  fetchWorkbenchTaskDetail,
  fetchWorkbenchTasks,
  revertWorkbenchTask,
  saveWorkbenchTask,
  verifyWorkbenchTask,
} from "../api";
import type {
  WorkbenchCheck,
  WorkbenchCollectionId,
  WorkbenchOverview,
  WorkbenchTaskDetail,
  WorkbenchTaskSummary,
  WorkbenchTurn,
  WorkbenchTurnMode,
  WorkbenchVerifyResponse,
} from "../types";

const BUCKETS = [
  { id: "all", label: "All" },
  { id: "engineering", label: "Engineering" },
  { id: "recovery", label: "Recovery" },
  { id: "executive", label: "Executive" },
  { id: "communication", label: "Communication" },
] as const;

const EDITABLE_BUCKETS = ["engineering", "recovery", "executive", "communication"] as const;

const TEMPLATES: Record<
  string,
  { label: string; description: string; bucket: string; turns: WorkbenchTurn[] }
> = {
  sft: {
    label: "Multi-Turn SFT Episode",
    description: "Standard user prompt followed by a verified model answer or tool call.",
    bucket: "engineering",
    turns: [
      { turnIndex: 0, role: "user", content: "", mode: "context" },
      { turnIndex: 1, role: "assistant", content: "", reasoning: "", toolCalls: [], mode: "learn" },
    ],
  },
  recovery: {
    label: "Correction / Recovery Pair",
    description: "Failed Attempt 1 (0x context only) -> human correction -> Recovery Attempt 2 (1.25x).",
    bucket: "recovery",
    turns: [
      { turnIndex: 0, role: "user", content: "", mode: "context" },
      { turnIndex: 1, role: "assistant", content: "", mode: "context" },
      { turnIndex: 2, role: "user", content: "", mode: "context" },
      { turnIndex: 3, role: "assistant", content: "", mode: "recovery" },
    ],
  },
  choice: {
    label: "Executive Choice / Decision",
    description: "Scenario and tradeoffs followed by the decisive recommendation.",
    bucket: "executive",
    turns: [
      { turnIndex: 0, role: "user", content: "", mode: "context" },
      { turnIndex: 1, role: "assistant", content: "", mode: "learn" },
    ],
  },
};

function fmtNum(n: number | null | undefined): string {
  if (n == null || Number.isNaN(n)) return "0";
  return n.toLocaleString("en-US");
}

function LossSparkline({
  points,
}: {
  points: Array<{ epoch: number; meanLoss: number }>;
}): React.ReactElement | null {
  if (!points || points.length < 2) return null;
  const w = 300;
  const h = 54;
  const padX = 6;
  const padY = 6;
  const maxVal = Math.max(...points.map((p) => p.meanLoss), 0.12);
  const minVal = 0;
  const coords = points.map((p, i) => {
    const x = padX + (i / (points.length - 1)) * (w - padX * 2);
    const y = h - padY - ((p.meanLoss - minVal) / (maxVal - minVal)) * (h - padY * 2);
    return { x, y, ...p };
  });
  const d = coords.map((c, i) => `${i === 0 ? "M" : "L"}${c.x.toFixed(1)},${c.y.toFixed(1)}`).join(" ");
  const thresholdY = h - padY - ((0.1 - minVal) / (maxVal - minVal)) * (h - padY * 2);

  return (
    <svg className="wb-sparkline" viewBox={`0 0 ${w} ${h}`} aria-label="32-row overfit loss curve">
      <line
        x1={padX}
        y1={thresholdY}
        x2={w - padX}
        y2={thresholdY}
        stroke="var(--jade)"
        strokeWidth="1"
        strokeDasharray="3 3"
        opacity="0.65"
      />
      <path d={d} fill="none" stroke="var(--ink)" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round" />
      {coords.map((c) => (
        <circle key={c.epoch} cx={c.x} cy={c.y} r="2.4" fill="var(--pane)" stroke="var(--ink)" strokeWidth="1.4" />
      ))}
    </svg>
  );
}

export function TaskWorkbenchView(): React.ReactElement {
  const [overview, setOverview] = useState<WorkbenchOverview | null>(null);
  const [collection, setCollection] = useState<WorkbenchCollectionId>("sanity32");
  const [split, setSplit] = useState<string>("train");
  const [bucketFilter, setBucketFilter] = useState<string>("all");
  const [searchQuery, setSearchQuery] = useState<string>("");
  const [items, setItems] = useState<WorkbenchTaskSummary[]>([]);
  const [totalItems, setTotalItems] = useState<number>(0);
  const [hasMore, setHasMore] = useState<boolean>(false);
  const [listLoading, setListLoading] = useState<boolean>(false);

  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [mobileShowDetail, setMobileShowDetail] = useState<boolean>(false);
  const [detail, setDetail] = useState<WorkbenchTaskDetail | null>(null);
  const [detailLoading, setDetailLoading] = useState<boolean>(false);

  // Editable draft state for currently open task
  const [draftTitle, setDraftTitle] = useState<string>("");
  const [draftBucket, setDraftBucket] = useState<string>("engineering");
  const [draftTurns, setDraftTurns] = useState<WorkbenchTurn[]>([]);
  const [editingTurnIdx, setEditingTurnIdx] = useState<number | null>(null);
  const [dirty, setDirty] = useState<boolean>(false);

  // View toggles
  const [inspectMode, setInspectMode] = useState<"readable" | "tokens">("readable");
  const [envTab, setEnvTab] = useState<"brief" | "docs" | "oracle">("brief");
  const [selectedDocId, setSelectedDocId] = useState<string | null>(null);
  const [selectedCheckId, setSelectedCheckId] = useState<string | null>(null);
  const [showRunsProof, setShowRunsProof] = useState<boolean>(false);

  // Action busy/feedback state
  const [saving, setSaving] = useState<boolean>(false);
  const [verifying, setVerifying] = useState<boolean>(false);
  const [liveVerify, setLiveVerify] = useState<WorkbenchVerifyResponse | null>(null);
  const [banner, setBanner] = useState<{ tone: "ok" | "err"; text: string } | null>(null);

  // Create New Task modal
  const [createOpen, setCreateOpen] = useState<boolean>(false);
  const [createTemplate, setCreateTemplate] = useState<string>("sft");
  const [createTitle, setCreateTitle] = useState<string>("");
  const [createBucket, setCreateBucket] = useState<string>("engineering");
  const [createPrompt, setCreatePrompt] = useState<string>("");
  const [createAttempt1, setCreateAttempt1] = useState<string>("");
  const [createCorrection, setCreateCorrection] = useState<string>("");
  const [createAnswer, setCreateAnswer] = useState<string>("");

  const searchDebounceRef = useRef<number | null>(null);

  const loadOverview = useCallback(async () => {
    try {
      const ov = await fetchWorkbenchOverview();
      setOverview(ov);
    } catch (err) {
      setBanner({ tone: "err", text: `Could not load workbench overview: ${String(err)}` });
    }
  }, []);

  const loadList = useCallback(
    async (col: WorkbenchCollectionId, sp: string, bkt: string, q: string, offset = 0, append = false) => {
      setListLoading(true);
      try {
        const res = await fetchWorkbenchTasks({
          collection: col,
          split: sp,
          bucket: bkt,
          q,
          offset,
          limit: 60,
        });
        setItems((prev) => (append ? [...prev, ...res.items] : res.items));
        setTotalItems(res.total);
        setHasMore(res.hasMore);
        if (!append) {
          setSelectedId((cur) => {
            if (cur && res.items.some((i) => i.taskId === cur)) return cur;
            return res.items[0]?.taskId ?? null;
          });
        }
      } catch (err) {
        setBanner({ tone: "err", text: `Could not load tasks: ${String(err)}` });
      } finally {
        setListLoading(false);
      }
    },
    []
  );

  const loadDetail = useCallback(async (col: WorkbenchCollectionId, tid: string, sp: string) => {
    setDetailLoading(true);
    setLiveVerify(null);
    setSelectedCheckId(null);
    setEditingTurnIdx(null);
    try {
      const det = await fetchWorkbenchTaskDetail({ collection: col, id: tid, split: sp });
      setDetail(det);
      setDraftTitle(det.title || "");
      setDraftBucket(det.bucket || "engineering");
      setDraftTurns(det.turns ? det.turns.map((t) => ({ ...t })) : []);
      setDirty(false);
      if (det.covenant?.documents?.length) {
        setSelectedDocId(det.covenant.documents[0].docId);
      }
    } catch (err) {
      setBanner({ tone: "err", text: `Could not open task: ${String(err)}` });
    } finally {
      setDetailLoading(false);
    }
  }, []);

  useEffect(() => {
    void loadOverview();
  }, [loadOverview]);

  useEffect(() => {
    if (searchDebounceRef.current) window.clearTimeout(searchDebounceRef.current);
    searchDebounceRef.current = window.setTimeout(() => {
      void loadList(collection, split, bucketFilter, searchQuery, 0, false);
    }, 120);
    return () => {
      if (searchDebounceRef.current) window.clearTimeout(searchDebounceRef.current);
    };
  }, [collection, split, bucketFilter, searchQuery, loadList]);

  useEffect(() => {
    if (!selectedId) {
      setDetail(null);
      return;
    }
    void loadDetail(collection, selectedId, split);
  }, [collection, selectedId, split, loadDetail]);

  // Fast keyboard navigation (`j`/`k` step through tasks without sluggish animation)
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      const tag = (e.target as HTMLElement | null)?.tagName?.toLowerCase();
      if (tag === "input" || tag === "textarea" || tag === "select" || createOpen) return;
      if (e.key === "j" || e.key === "k") {
        if (!items.length) return;
        const idx = items.findIndex((x) => x.taskId === selectedId);
        const nextIdx =
          e.key === "j"
            ? Math.min(items.length - 1, idx < 0 ? 0 : idx + 1)
            : Math.max(0, idx <= 0 ? 0 : idx - 1);
        setSelectedId(items[nextIdx].taskId);
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [items, selectedId, createOpen]);

  const activeChecks: WorkbenchCheck[] = useMemo(() => {
    if (liveVerify?.checks) return liveVerify.checks;
    return detail?.checks ?? [];
  }, [liveVerify, detail]);

  const activeEval = useMemo(() => {
    if (liveVerify && detail?.kind !== "verifiable_env") {
      return {
        tokenizer: liveVerify.tokenizer || detail?.evaluation?.tokenizer || "",
        tokenCount: liveVerify.tokenCount ?? detail?.evaluation?.tokenCount ?? 0,
        supervisedTurns: liveVerify.supervisedTurns ?? detail?.evaluation?.supervisedTurns ?? 0,
        firstSupervisedTokenId: liveVerify.firstSupervisedTokenId ?? detail?.evaluation?.firstSupervisedTokenId,
        actionMass: liveVerify.actionMass ?? detail?.evaluation?.actionMass ?? 0,
        reasoningMass: liveVerify.reasoningMass ?? detail?.evaluation?.reasoningMass ?? 0,
        spans: liveVerify.spans ?? detail?.evaluation?.spans ?? [],
        renderedText: liveVerify.renderedText ?? detail?.evaluation?.renderedText ?? "",
        tokenIdsPreview: liveVerify.tokenIdsPreview ?? detail?.evaluation?.tokenIdsPreview ?? [],
        weightsPreview: liveVerify.weightsPreview ?? detail?.evaluation?.weightsPreview ?? [],
      };
    }
    return detail?.evaluation ?? null;
  }, [liveVerify, detail]);

  const updateTurn = (idx: number, patch: Partial<WorkbenchTurn>) => {
    setDraftTurns((prev) => prev.map((t, i) => (i === idx ? { ...t, ...patch } : t)));
    setDirty(true);
  };

  const addTurn = (role: "user" | "assistant" | "tool") => {
    setDraftTurns((prev) => [
      ...prev,
      {
        turnIndex: prev.length,
        role,
        content: "",
        reasoning: "",
        toolCalls: [],
        mode: role === "assistant" ? "learn" : "context",
      },
    ]);
    setEditingTurnIdx(draftTurns.length);
    setDirty(true);
  };

  const handleRunCheck = async () => {
    if (!detail) return;
    setVerifying(true);
    setBanner(null);
    try {
      const res = await verifyWorkbenchTask(
        detail.kind === "verifiable_env"
          ? { collection: "covenantClose", taskId: detail.taskId }
          : {
              collection: detail.collection,
              taskId: detail.taskId,
              arm: detail.arm || "actionFirst",
              turns: draftTurns,
            }
      );
      setLiveVerify(res);
      setBanner({
        tone: res.allPassed ? "ok" : "err",
        text:
          detail.kind === "verifiable_env"
            ? res.allPassed
              ? `Verifier passed: empty=${res.emptyScore}, gold=${res.goldScore}, Qwen4 XML=${res.xmlRoundTrip} (${res.elapsedMs}ms).`
              : `Verifier check failed: ${res.error || "inspect failing checks below."}`
            : res.allPassed
              ? `All ${res.checks.length} mechanical checks passed (${fmtNum(res.tokenCount)} Qwen4 tokens, first supervised token #${res.firstSupervisedTokenId}).`
              : "One or more mechanical checks failed. Inspect the red check pill below.",
      });
    } catch (err) {
      setBanner({ tone: "err", text: `Verification error: ${String(err)}` });
    } finally {
      setVerifying(false);
    }
  };

  const handleSaveRevision = async () => {
    if (!detail || detail.kind === "verifiable_env") return;
    setSaving(true);
    setBanner(null);
    try {
      const res = await saveWorkbenchTask({
        taskKey: detail.taskKey,
        collection: detail.collection,
        taskId: detail.taskId,
        split: detail.split,
        kind: detail.kind,
        title: draftTitle,
        bucket: draftBucket,
        arm: detail.arm || "actionFirst",
        product: detail.product,
        turns: draftTurns,
        revisionNote: "Edited in Task Workbench",
      });
      setDirty(false);
      setEditingTurnIdx(null);
      setLiveVerify({
        ...res.evaluation,
        allPassed: res.allPassed,
        checks: res.checks,
      });
      setBanner({
        tone: res.allPassed ? "ok" : "err",
        text: `Saved revision #${res.revisionNum} (${res.allPassed ? "all checks passed" : "saved with check warning"}). Immutable source archive untouched.`,
      });
      await Promise.all([
        loadOverview(),
        loadList(collection, split, bucketFilter, searchQuery, 0, false),
        loadDetail(collection, detail.taskId, split),
      ]);
    } catch (err) {
      setBanner({ tone: "err", text: `Save failed: ${String(err)}` });
    } finally {
      setSaving(false);
    }
  };

  const handleForkToCustom = async () => {
    if (!detail || detail.kind === "verifiable_env") return;
    setSaving(true);
    setBanner(null);
    try {
      const res = await saveWorkbenchTask({
        collection: "custom",
        kind: detail.kind,
        title: `${draftTitle || detail.title} (fork)`,
        bucket: draftBucket,
        split: "train",
        arm: detail.arm || "actionFirst",
        product: "custom",
        turns: draftTurns,
        revisionNote: `Forked from ${detail.taskKey}`,
      });
      setCollection("custom");
      setSelectedId(res.taskId);
      setBanner({ tone: "ok", text: `Forked to Custom Tasks (${res.taskId}).` });
      await loadOverview();
    } catch (err) {
      setBanner({ tone: "err", text: `Fork failed: ${String(err)}` });
    } finally {
      setSaving(false);
    }
  };

  const handleRevert = async () => {
    if (!detail) return;
    setSaving(true);
    setBanner(null);
    try {
      await revertWorkbenchTask(detail.taskKey);
      setDirty(false);
      setBanner({
        tone: "ok",
        text:
          detail.collection === "custom"
            ? "Custom task archived."
            : "Reverted to immutable source export.",
      });
      await loadOverview();
      await loadList(collection, split, bucketFilter, searchQuery, 0, false);
      if (detail.collection !== "custom") {
        await loadDetail(collection, detail.taskId, split);
      } else {
        setSelectedId(null);
      }
    } catch (err) {
      setBanner({ tone: "err", text: `Revert failed: ${String(err)}` });
    } finally {
      setSaving(false);
    }
  };

  const handleCreateSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    const turns: WorkbenchTurn[] =
      createTemplate === "recovery"
        ? [
            { turnIndex: 0, role: "user", content: createPrompt.trim(), mode: "context" },
            { turnIndex: 1, role: "assistant", content: createAttempt1.trim(), mode: "context" },
            { turnIndex: 2, role: "user", content: createCorrection.trim(), mode: "context" },
            { turnIndex: 3, role: "assistant", content: createAnswer.trim(), mode: "recovery" },
          ]
        : [
            { turnIndex: 0, role: "user", content: createPrompt.trim(), mode: "context" },
            { turnIndex: 1, role: "assistant", content: createAnswer.trim(), mode: "learn" },
          ];

    setSaving(true);
    try {
      const res = await saveWorkbenchTask({
        collection: "custom",
        kind: createTemplate === "choice" ? "choice_eval" : "sft_trajectory",
        title: createTitle.trim() || createPrompt.trim().slice(0, 80),
        bucket: createBucket,
        split: "train",
        arm: "actionFirst",
        turns,
        revisionNote: `Created from ${createTemplate} template`,
      });
      setCreateOpen(false);
      setCreateTitle("");
      setCreatePrompt("");
      setCreateAttempt1("");
      setCreateCorrection("");
      setCreateAnswer("");
      setCollection("custom");
      setSelectedId(res.taskId);
      setMobileShowDetail(true);
      setBanner({
        tone: res.allPassed ? "ok" : "err",
        text: `Created custom task (${res.taskId}): ${res.allPassed ? "all Qwen4 checks passed" : "inspect check warning"}.`,
      });
      await loadOverview();
    } catch (err) {
      setBanner({ tone: "err", text: `Create failed: ${String(err)}` });
    } finally {
      setSaving(false);
    }
  };

  const inv = overview?.manifest?.invariants as Record<string, unknown> | undefined;
  const fsa = overview?.manifest?.frozenSplitAudit as Record<string, unknown> | undefined;
  const parity = overview?.runs?.tinkerParity;
  const sft32 = overview?.runs?.sanity32Overfit;
  const showSplitSelector = collection === "actionFirst" || collection === "cappedReasoning";

  return (
    <div className="wb-root">
      {/* Quiet Status & Verified Run Bar */}
      <div className="wb-status-bar">
        <div className="wb-status-metrics">
          <span className="wb-status-chip">
            <span className="wb-dot is-pass" />
            <strong>{fmtNum(Number(inv?.immediateThinkCloseFirstTokens ?? 0))}</strong>
            <span>&lt;/think&gt; leaks</span>
          </span>
          <span className="wb-status-chip">
            <span className="wb-dot is-pass" />
            <strong>{fmtNum(Number(inv?.codexCommentaryTargets ?? 0))}</strong>
            <span>commentary targets</span>
          </span>
          <span className="wb-status-chip">
            <Lock size={12} />
            <strong>{fmtNum(Number(fsa?.totalLockedGroups ?? 0))}</strong>
            <span>locked split groups</span>
          </span>
          {parity?.available && (
            <span className="wb-status-chip">
              <span className={`wb-dot ${parity.passed19of20Gate ? "is-pass" : "is-fail"}`} />
              <strong>
                {parity.localAdaptedHits}/20
              </strong>
              <span>MLX parity</span>
            </span>
          )}
          {sft32?.available && (
            <span className="wb-status-chip">
              <span className={`wb-dot ${sft32.passedTargetLoss ? "is-pass" : "is-warn"}`} />
              <strong>
                {sft32.initialEpochLoss?.toFixed(2)} &rarr; {sft32.finalEpochLoss?.toFixed(3)}
              </strong>
              <span>32-row loss</span>
            </span>
          )}
        </div>

        <div className="wb-status-actions">
          {(parity?.available || sft32?.available) && (
            <button
              type="button"
              className="wb-btn is-subtle"
              onClick={() => setShowRunsProof((v) => !v)}
            >
              <Sparkles size={13} />
              {showRunsProof ? "Hide Run Proofs" : "Run Proofs"}
            </button>
          )}
          <button
            type="button"
            className="wb-btn is-ink"
            onClick={() => setCreateOpen(true)}
          >
            <Plus size={14} />
            New Task
          </button>
        </div>
      </div>

      {/* Expandable Live Tinker ZDR + MLX Proof Cards */}
      {showRunsProof && (parity?.available || sft32?.available) && (
        <div className="wb-runs-drawer">
          {parity?.available && (
            <div className="wb-run-card">
              <div className="wb-run-head">
                <span className="wb-run-title">Tinker ZDR &harr; Local M5 Max MLX Parity</span>
                <span className={`wb-tag ${parity.passed19of20Gate ? "is-jade" : "is-crimson"}`}>
                  {parity.passed19of20Gate ? "PASSED (>= 19/20)" : "FAILED"}
                </span>
              </div>
              <div className="wb-run-kpis">
                <span>
                  Base model: <strong>{parity.baseModel}</strong>
                </span>
                <span>
                  Tinker: <strong>{parity.baseHits}/20 &rarr; {parity.tinkerHits}/20</strong>
                </span>
                <span>
                  Local M5 Max: <strong>{parity.localBaseHits}/20 &rarr; {parity.localAdaptedHits}/20</strong>
                </span>
                <span>
                  LoRA modules: <strong>{parity.wrappedModules}</strong>
                </span>
              </div>
              <div className="wb-turn-sub">
                860/860 Tinker tensors converted with exact rank-48 fused QKV + 256-expert SwitchLinear broadcast ({parity.elapsedSeconds}s local eval).
              </div>
            </div>
          )}
          {sft32?.available && (
            <div className="wb-run-card">
              <div className="wb-run-head">
                <span className="wb-run-title">32-Row Stratified Overfit Check (Tinker ZDR)</span>
                <span className={`wb-tag ${sft32.passedTargetLoss ? "is-jade" : "is-brass"}`}>
                  {sft32.passedTargetLoss ? "PASSED (< 0.10)" : "RUNNING"}
                </span>
              </div>
              <div className="wb-run-kpis">
                <span>
                  Loss: <strong>{sft32.initialEpochLoss?.toFixed(3)} &rarr; {sft32.finalEpochLoss?.toFixed(4)}</strong>
                </span>
                <span>
                  Tokens: <strong>{fmtNum(sft32.totalTokens)}</strong> ({fmtNum(sft32.supervisedTokens)} supervised)
                </span>
                <span>
                  Epochs: <strong>{sft32.lossHistory?.length ?? 0}</strong> ({Math.round((sft32.elapsedSeconds ?? 0) / 60)}m)
                </span>
              </div>
              {sft32.lossHistory && sft32.lossHistory.length > 1 && (
                <LossSparkline points={sft32.lossHistory} />
              )}
            </div>
          )}
        </div>
      )}

      {banner && (
        <div
          className="wb-status-bar"
          role="status"
          style={{
            borderColor: banner.tone === "ok" ? "var(--jade)" : "var(--crimson)",
          }}
        >
          <span className="wb-status-chip">
            {banner.tone === "ok" ? (
              <CheckCircle2 size={14} color="var(--jade)" />
            ) : (
              <XCircle size={14} color="var(--crimson)" />
            )}
            <span>{banner.text}</span>
          </span>
          <button type="button" className="wb-btn" onClick={() => setBanner(null)}>
            Dismiss
          </button>
        </div>
      )}

      {/* Primary Split Workbench */}
      <div className={`wb-workspace ${mobileShowDetail ? "has-mobile-detail" : ""}`}>
        {/* Left Rail */}
        <aside className="wb-rail" aria-label="Task collections and list">
          <div className="wb-rail-top">
            <div className="wb-collections" role="tablist" aria-label="Dataset collections">
              {(overview?.collections ?? []).map((col) => (
                <button
                  key={col.id}
                  type="button"
                  role="tab"
                  aria-selected={collection === col.id}
                  className={`wb-col-pill ${collection === col.id ? "is-active" : ""}`}
                  onClick={() => {
                    if (col.id !== collection) {
                      setSelectedId(null);
                      setDetail(null);
                      setLiveVerify(null);
                    }
                    setCollection(col.id);
                    setBucketFilter("all");
                    setMobileShowDetail(false);
                  }}
                  title={col.subtitle}
                >
                  <span>{col.label}</span>
                  <span className="wb-col-count">{fmtNum(col.count)}</span>
                </button>
              ))}
            </div>

            {showSplitSelector && (
              <div className="wb-split-row" aria-label="Split selector">
                {(["train", "valid", "test"] as const).map((sp) => (
                  <button
                    key={sp}
                    type="button"
                    className={`wb-mini-pill ${split === sp ? "is-active" : ""}`}
                    onClick={() => {
                      if (sp !== split) {
                        setSelectedId(null);
                        setDetail(null);
                        setLiveVerify(null);
                      }
                      setSplit(sp);
                    }}
                  >
                    {sp === "train" ? "Train" : sp === "valid" ? "Validation" : "Frozen Test"}
                  </button>
                ))}
              </div>
            )}

            <div className="wb-search-row">
              <input
                type="search"
                className="wb-search-input"
                placeholder="Filter tasks, prompts, IDs..."
                value={searchQuery}
                onChange={(e) => setSearchQuery(e.target.value)}
                aria-label="Filter tasks"
              />
            </div>

            {collection !== "covenantClose" && collection !== "choiceHoldout150" && (
              <div className="wb-bucket-row" aria-label="Domain buckets">
                {BUCKETS.map((b) => (
                  <button
                    key={b.id}
                    type="button"
                    className={`wb-mini-pill ${bucketFilter === b.id ? "is-active" : ""}`}
                    onClick={() => setBucketFilter(b.id)}
                  >
                    {b.label}
                  </button>
                ))}
              </div>
            )}
          </div>

          <div className="wb-list" role="listbox" aria-label="Tasks">
            {listLoading && items.length === 0 ? (
              <div className="wb-empty">Loading tasks...</div>
            ) : items.length === 0 ? (
              <div className="wb-empty">
                <span>
                  {collection === "custom"
                    ? "No custom or forked tasks yet."
                    : "No tasks match the current filter."}
                </span>
                {collection === "custom" && (
                  <button type="button" className="wb-btn is-primary" onClick={() => setCreateOpen(true)}>
                    <Plus size={13} /> Create First Task
                  </button>
                )}
              </div>
            ) : (
              <>
                {items.map((item) => {
                  const selected = item.taskId === selectedId;
                  return (
                    <button
                      key={item.taskKey}
                      type="button"
                      role="option"
                      aria-selected={selected}
                      className={`wb-list-item ${selected ? "is-selected" : ""}`}
                      onClick={() => {
                        setSelectedId(item.taskId);
                        setMobileShowDetail(true);
                      }}
                    >
                      <span className="wb-item-title">{item.title}</span>
                      <div className="wb-item-meta">
                        <span className="wb-item-badges">
                          <span className={`wb-dot ${item.allChecksPassed === false ? "is-fail" : item.hasEdits ? "is-warn" : "is-pass"}`} />
                          <span>{item.bucket}</span>
                          <span>&middot;</span>
                          <span>{item.product}</span>
                        </span>
                        <span>
                          {item.kind === "verifiable_env"
                            ? "Executable env"
                            : `${fmtNum(item.tokenCount)} tok`}
                        </span>
                      </div>
                    </button>
                  );
                })}
                {hasMore && (
                  <button
                    type="button"
                    className="wb-btn is-subtle"
                    disabled={listLoading}
                    onClick={() => void loadList(collection, split, bucketFilter, searchQuery, items.length, true)}
                  >
                    Load more ({items.length} of {fmtNum(totalItems)})
                  </button>
                )}
              </>
            )}
          </div>
        </aside>

        {/* Right Detail & Direct-Manipulation Canvas */}
        <section className="wb-canvas" aria-label="Task inspector and editor">
          {detailLoading || !detail ? (
            <div className="wb-empty">
              {detailLoading ? "Opening task..." : "Select a task on the left or create a new one."}
            </div>
          ) : (
            <>
              <div className="wb-canvas-header">
                <div className="wb-canvas-top-row">
                  <div className="wb-title-block">
                    <button
                      type="button"
                      className="wb-btn wb-mobile-back"
                      onClick={() => setMobileShowDetail(false)}
                    >
                      <ArrowLeft size={13} /> All Tasks
                    </button>
                    {detail.kind === "verifiable_env" ? (
                      <h2 style={{ margin: 0, fontSize: 19, fontWeight: 600, letterSpacing: "-0.02em" }}>
                        {detail.title}
                      </h2>
                    ) : (
                      <input
                        type="text"
                        className="wb-title-input"
                        value={draftTitle}
                        onChange={(e) => {
                          setDraftTitle(e.target.value);
                          setDirty(true);
                        }}
                        aria-label="Task title"
                      />
                    )}
                    <div className="wb-meta-line">
                      <span className="wb-tag">{detail.product}</span>
                      <span className="wb-tag">
                        <Lock size={10} /> {detail.split}
                      </span>
                      {detail.kind !== "verifiable_env" ? (
                        <select
                          className="wb-select"
                          value={draftBucket}
                          onChange={(e) => {
                            setDraftBucket(e.target.value);
                            setDirty(true);
                          }}
                          aria-label="Domain bucket"
                        >
                          {EDITABLE_BUCKETS.map((b) => (
                            <option key={b} value={b}>
                              Bucket: {b}
                            </option>
                          ))}
                        </select>
                      ) : (
                        <span className="wb-tag is-jade">Verifiable environment</span>
                      )}
                      {detail.hasEdits && (
                        <span className="wb-tag is-brass">
                          Edited (rev #{detail.revisionNum})
                        </span>
                      )}
                      {activeEval && (
                        <span>
                          {fmtNum(activeEval.tokenCount)} tokens &middot; action mass {activeEval.actionMass.toFixed(1)}
                          {activeEval.reasoningMass > 0
                            ? ` · reasoning mass ${activeEval.reasoningMass.toFixed(1)}`
                            : ""}
                        </span>
                      )}
                    </div>
                  </div>
                </div>

                <div className="wb-toolbar">
                  <div className="wb-btn-group">
                    <button
                      type="button"
                      className="wb-btn is-ink"
                      disabled={verifying}
                      onClick={() => void handleRunCheck()}
                    >
                      <Play size={12} />
                      {verifying ? "Checking..." : "Run Check"}
                    </button>
                    {detail.kind !== "verifiable_env" && (
                      <>
                        <button
                          type="button"
                          className={`wb-btn ${dirty ? "is-primary" : ""}`}
                          disabled={saving || !dirty}
                          onClick={() => void handleSaveRevision()}
                        >
                          <Save size={12} />
                          {saving ? "Saving..." : dirty ? "Save Revision" : "Saved"}
                        </button>
                        {detail.collection !== "custom" && (
                          <button
                            type="button"
                            className="wb-btn is-subtle"
                            disabled={saving}
                            onClick={() => void handleForkToCustom()}
                          >
                            <Copy size={12} /> Fork to Custom
                          </button>
                        )}
                        {(detail.hasEdits || detail.collection === "custom") && (
                          <button
                            type="button"
                            className="wb-btn is-subtle"
                            disabled={saving}
                            onClick={() => void handleRevert()}
                          >
                            <RotateCcw size={12} />
                            {detail.collection === "custom" ? "Archive" : "Revert"}
                          </button>
                        )}
                      </>
                    )}
                  </div>

                  {detail.kind !== "verifiable_env" && (
                    <div className="wb-segment" role="tablist" aria-label="Inspection mode">
                      <button
                        type="button"
                        role="tab"
                        aria-selected={inspectMode === "readable"}
                        className={`wb-seg-btn ${inspectMode === "readable" ? "is-active" : ""}`}
                        onClick={() => setInspectMode("readable")}
                      >
                        Readable
                      </button>
                      <button
                        type="button"
                        role="tab"
                        aria-selected={inspectMode === "tokens"}
                        className={`wb-seg-btn ${inspectMode === "tokens" ? "is-active" : ""}`}
                        onClick={() => setInspectMode("tokens")}
                      >
                        Exact Trainer Tokens
                      </button>
                    </div>
                  )}
                </div>
              </div>

              {/* Mechanical Checks Strip */}
              <div className="wb-checks-strip" aria-label="Mechanical verification checks">
                {activeChecks.map((chk) => (
                  <button
                    key={chk.id}
                    type="button"
                    className={`wb-check-pill ${chk.passed ? "is-pass" : "is-fail"}`}
                    onClick={() => setSelectedCheckId((cur) => (cur === chk.id ? null : chk.id))}
                    title={chk.detail}
                  >
                    {chk.passed ? <CheckCircle2 size={12} /> : <XCircle size={12} />}
                    <span>{chk.label}</span>
                  </button>
                ))}
                {selectedCheckId && (
                  <div className="wb-check-detail">
                    {activeChecks.find((c) => c.id === selectedCheckId)?.detail}
                  </div>
                )}
              </div>

              {/* Main Body */}
              <div className="wb-canvas-body">
                {detail.kind === "verifiable_env" && detail.covenant ? (
                  <>
                    <div className="wb-segment" role="tablist" aria-label="Environment sections">
                      {(
                        [
                          ["brief", "1. Task Brief"],
                          ["docs", `2. Workspace Docs (${detail.covenant.documents.length})`],
                          ["oracle", `3. Oracle Steps & Verifier (${detail.covenant.oracleActions.length})`],
                        ] as const
                      ).map(([id, lbl]) => (
                        <button
                          key={id}
                          type="button"
                          role="tab"
                          aria-selected={envTab === id}
                          className={`wb-seg-btn ${envTab === id ? "is-active" : ""}`}
                          onClick={() => setEnvTab(id)}
                        >
                          {lbl}
                        </button>
                      ))}
                    </div>

                    {envTab === "brief" && (
                      <div className="wb-turn-card">
                        <div className="wb-turn-head">
                          <span className="wb-turn-role">
                            <FlaskConical size={13} />
                            {detail.covenant.companyName || detail.covenant.taskId}
                          </span>
                          <span className="wb-turn-sub">
                            {detail.covenant.periodStart} to {detail.covenant.periodEnd} &middot; {detail.covenant.difficulty || detail.covenant.family}
                          </span>
                        </div>
                        <div className="wb-turn-body">
                          {detail.covenant.instructionMd || detail.covenant.initialObservation}
                        </div>
                      </div>
                    )}

                    {envTab === "docs" && (
                      <div className="wb-doc-layout">
                        <div className="wb-doc-list">
                          {detail.covenant.documents.map((doc) => (
                            <button
                              key={doc.docId}
                              type="button"
                              className={`wb-list-item ${selectedDocId === doc.docId ? "is-selected" : ""}`}
                              onClick={() => setSelectedDocId(doc.docId)}
                            >
                              <span className="wb-item-title">
                                <FileText size={12} style={{ marginRight: 5, verticalAlign: -1 }} />
                                {doc.docId}
                              </span>
                              <span className="wb-item-meta">{fmtNum(doc.chars)} chars</span>
                            </button>
                          ))}
                        </div>
                        <div className="wb-turn-card">
                          <div className="wb-turn-head">
                            <span className="wb-turn-role">{selectedDocId}</span>
                          </div>
                          <div className="wb-turn-body">
                            {detail.covenant.documents.find((d) => d.docId === selectedDocId)?.content || ""}
                          </div>
                        </div>
                      </div>
                    )}

                    {envTab === "oracle" && (
                      <>
                        {detail.covenant.oracleActions.map((act, idx) => (
                          <div key={idx} className="wb-tool-card">
                            <div className="wb-turn-head">
                              <span className="wb-tool-name">
                                Step {idx + 1}: {act.name}
                              </span>
                            </div>
                            <pre className="wb-tool-args">
                              {JSON.stringify(act.arguments ?? {}, null, 2)}
                            </pre>
                          </div>
                        ))}
                        {liveVerify?.verificationReport && (
                          <div className="wb-turn-card">
                            <div className="wb-turn-head">
                              <span className="wb-turn-role">Live Verifier Output</span>
                              <span className="wb-tag is-jade">
                                Gold {liveVerify.goldScore} / Empty {liveVerify.emptyScore} / XML {liveVerify.xmlRoundTrip}
                              </span>
                            </div>
                            <pre className="wb-raw-pre">
                              {JSON.stringify(liveVerify.verificationReport, null, 2)}
                            </pre>
                          </div>
                        )}
                      </>
                    )}
                  </>
                ) : inspectMode === "readable" ? (
                  <>
                    {draftTurns.map((turn, idx) => {
                      const isEditing = editingTurnIdx === idx;
                      const isAssistant = turn.role === "assistant";
                      const roleLabel =
                        turn.role === "user"
                          ? "You (Prompt)"
                          : turn.role === "tool"
                            ? "Tool Output"
                            : "Model";

                      return (
                        <div
                          key={idx}
                          className={`wb-turn-card ${turn.role === "user" ? "is-user" : ""} ${
                            turn.mode === "context" && isAssistant ? "is-context" : ""
                          } ${turn.mode === "excluded" ? "is-excluded" : ""}`}
                        >
                          <div className="wb-turn-head">
                            <span className="wb-turn-role">
                              {turn.role === "tool" && <Terminal size={12} />}
                              <span>
                                {roleLabel} #{idx + 1}
                              </span>
                              {turn.tokenCount ? (
                                <span className="wb-turn-sub">
                                  {fmtNum(turn.tokenCount)} tok &middot; mass {(turn.actionMass ?? 0).toFixed(1)}
                                </span>
                              ) : null}
                            </span>

                            <div className="wb-btn-group">
                              {isAssistant && (
                                <div className="wb-segment" role="radiogroup" aria-label={`Training weight for turn ${idx + 1}`}>
                                  {(
                                    [
                                      ["context", "Context 0x"],
                                      ["learn", "Learn 1.0x"],
                                      ["recovery", "Recovery 1.25x"],
                                      ["excluded", "Exclude"],
                                    ] as ReadonlyArray<readonly [WorkbenchTurnMode, string]>
                                  ).map(([m, label]) => (
                                    <button
                                      key={m}
                                      type="button"
                                      role="radio"
                                      aria-checked={turn.mode === m}
                                      className={`wb-seg-btn is-${m} ${turn.mode === m ? "is-active" : ""}`}
                                      onClick={() => updateTurn(idx, { mode: m })}
                                    >
                                      {label}
                                    </button>
                                  ))}
                                </div>
                              )}
                              <button
                                type="button"
                                className="wb-btn is-subtle"
                                onClick={() => setEditingTurnIdx(isEditing ? null : idx)}
                              >
                                <Pencil size={11} />
                                {isEditing ? "Done" : "Edit"}
                              </button>
                            </div>
                          </div>

                          {turn.mode === "excluded" ? (
                            <div className="wb-turn-sub">
                              Excluded from training. Click Learn 1.0x or Context 0x above to restore.
                            </div>
                          ) : isEditing ? (
                            <>
                              <textarea
                                className={`wb-turn-textarea ${turn.role === "tool" ? "is-mono" : ""}`}
                                value={turn.content}
                                onChange={(e) => updateTurn(idx, { content: e.target.value })}
                                placeholder={
                                  turn.role === "user"
                                    ? "Enter user prompt..."
                                    : turn.role === "tool"
                                      ? "Enter tool output..."
                                      : "Enter model answer..."
                                }
                              />
                              {isAssistant && (
                                <div className="wb-field">
                                  <label>Optional reasoning trace (used in Capped Reasoning arm only)</label>
                                  <textarea
                                    className="wb-turn-textarea"
                                    value={turn.reasoning || ""}
                                    onChange={(e) => updateTurn(idx, { reasoning: e.target.value })}
                                    placeholder="Leave blank for action-only training..."
                                  />
                                </div>
                              )}
                            </>
                          ) : (
                            <>
                              {turn.reasoning && (
                                <div className="wb-reasoning-box">
                                  <strong style={{ display: "block", fontSize: 11, marginBottom: 4 }}>
                                    Reasoning ({turn.reasoningTier || "capped"})
                                  </strong>
                                  {turn.reasoning}
                                </div>
                              )}
                              {turn.content && <div className="wb-turn-body">{turn.content}</div>}
                              {(turn.toolCalls ?? []).map((tc, tci) => (
                                <div key={tci} className="wb-tool-card">
                                  <span className="wb-tool-name">{tc.name}</span>
                                  <pre className="wb-tool-args">
                                    {typeof tc.arguments === "string"
                                      ? tc.arguments
                                      : JSON.stringify(tc.arguments, null, 2)}
                                  </pre>
                                </div>
                              ))}
                            </>
                          )}
                        </div>
                      );
                    })}

                    <div className="wb-add-turn-bar">
                      <button type="button" className="wb-btn is-subtle" onClick={() => addTurn("user")}>
                        <Plus size={12} /> Add User Turn
                      </button>
                      <button type="button" className="wb-btn is-subtle" onClick={() => addTurn("assistant")}>
                        <Plus size={12} /> Add Model Turn
                      </button>
                      <button type="button" className="wb-btn is-subtle" onClick={() => addTurn("tool")}>
                        <Plus size={12} /> Add Tool Output
                      </button>
                    </div>
                  </>
                ) : (
                  /* Exact Trainer Tokens View — Zero Hidden Magic */
                  <>
                    <div className="wb-turn-card">
                      <div className="wb-turn-head">
                        <span className="wb-turn-role">Per-Component Loss Spans</span>
                        <span className="wb-turn-sub">
                          Tokenizer: {activeEval?.tokenizer} &middot; First supervised token ID:{" "}
                          <strong>{activeEval?.firstSupervisedTokenId ?? "none"}</strong>
                        </span>
                      </div>
                      <table className="wb-token-table">
                        <thead>
                          <tr>
                            <th>Turn</th>
                            <th>Component</th>
                            <th>Tokens</th>
                            <th>First Token ID</th>
                            <th>Share</th>
                            <th>Loss Mass</th>
                          </tr>
                        </thead>
                        <tbody>
                          {(activeEval?.spans ?? []).map((sp, i) => (
                            <tr key={i}>
                              <td>#{(sp.turnIndex ?? 0) + 1}</td>
                              <td>
                                {sp.component}
                                {sp.tier ? ` (${sp.tier})` : ""}
                              </td>
                              <td>{fmtNum(sp.tokenCount ?? 0)}</td>
                              <td>{sp.firstTokenId ?? "-"}</td>
                              <td>{sp.share != null ? `${sp.share}x` : "0x"}</td>
                              <td>{(sp.mass ?? 0).toFixed(3)}</td>
                            </tr>
                          ))}
                        </tbody>
                      </table>
                    </div>

                    <div className="wb-turn-card">
                      <div className="wb-turn-head">
                        <span className="wb-turn-role">
                          First {(activeEval?.tokenIdsPreview ?? []).length} Token IDs &amp; Float Weights
                        </span>
                        <span className="wb-turn-sub">Green chips receive gradient weight &gt; 0.0</span>
                      </div>
                      <div className="wb-token-chips">
                        {(activeEval?.tokenIdsPreview ?? []).map((tid, i) => {
                          const w = (activeEval?.weightsPreview ?? [])[i] ?? 0;
                          return (
                            <span
                              key={i}
                              className={`wb-tok-chip ${w > 0 ? "is-weighted" : ""}`}
                              title={`pos ${i} | token ${tid} | weight ${w}`}
                            >
                              {tid}
                              {w > 0 ? `:${w.toFixed(2)}` : ""}
                            </span>
                          );
                        })}
                      </div>
                    </div>

                    <div className="wb-turn-card">
                      <div className="wb-turn-head">
                        <span className="wb-turn-role">Exact Qwen4 Chat-Template Input</span>
                      </div>
                      <pre className="wb-raw-pre">{activeEval?.renderedText ?? ""}</pre>
                    </div>
                  </>
                )}
              </div>
            </>
          )}
        </section>
      </div>

      {/* Create New Task Modal */}
      {createOpen && (
        <div
          className="wb-modal-backdrop"
          role="dialog"
          aria-modal="true"
          aria-label="Create new training task"
          onClick={(e) => {
            if (e.target === e.currentTarget) setCreateOpen(false);
          }}
        >
          <form className="wb-modal" onSubmit={(e) => void handleCreateSubmit(e)}>
            <div className="wb-run-head">
              <h3 style={{ margin: 0, fontSize: 17, fontWeight: 600, letterSpacing: "-0.02em" }}>
                Create Training Task
              </h3>
              <button type="button" className="wb-btn" onClick={() => setCreateOpen(false)}>
                Cancel
              </button>
            </div>

            <div className="wb-segment" role="radiogroup" aria-label="Task template">
              {Object.entries(TEMPLATES).map(([id, tmpl]) => (
                <button
                  key={id}
                  type="button"
                  role="radio"
                  aria-checked={createTemplate === id}
                  className={`wb-seg-btn ${createTemplate === id ? "is-active" : ""}`}
                  onClick={() => {
                    setCreateTemplate(id);
                    setCreateBucket(tmpl.bucket);
                  }}
                >
                  {tmpl.label}
                </button>
              ))}
            </div>
            <div className="wb-turn-sub">{TEMPLATES[createTemplate].description}</div>

            <div className="wb-field">
              <label htmlFor="wb-new-title">Task title</label>
              <input
                id="wb-new-title"
                type="text"
                className="wb-search-input"
                value={createTitle}
                onChange={(e) => setCreateTitle(e.target.value)}
                placeholder="Short human-readable name..."
                required
              />
            </div>

            <div className="wb-field">
              <label htmlFor="wb-new-bucket">Domain bucket</label>
              <select
                id="wb-new-bucket"
                className="wb-select"
                value={createBucket}
                onChange={(e) => setCreateBucket(e.target.value)}
              >
                {EDITABLE_BUCKETS.map((b) => (
                  <option key={b} value={b}>
                    {b}
                  </option>
                ))}
              </select>
            </div>

            <div className="wb-field">
              <label htmlFor="wb-new-prompt">User prompt (Context 0x)</label>
              <textarea
                id="wb-new-prompt"
                className="wb-turn-textarea"
                value={createPrompt}
                onChange={(e) => setCreatePrompt(e.target.value)}
                placeholder="What is the user asking the model to do?"
                required
              />
            </div>

            {createTemplate === "recovery" && (
              <>
                <div className="wb-field">
                  <label htmlFor="wb-new-a1">Rejected Attempt 1 (Context 0x, never supervised)</label>
                  <textarea
                    id="wb-new-a1"
                    className="wb-turn-textarea"
                    value={createAttempt1}
                    onChange={(e) => setCreateAttempt1(e.target.value)}
                    placeholder="What mistake did the model make first?"
                    required
                  />
                </div>
                <div className="wb-field">
                  <label htmlFor="wb-new-corr">Human correction / intervention (Context 0x)</label>
                  <textarea
                    id="wb-new-corr"
                    className="wb-turn-textarea"
                    value={createCorrection}
                    onChange={(e) => setCreateCorrection(e.target.value)}
                    placeholder="How did you steer or correct it?"
                    required
                  />
                </div>
              </>
            )}

            <div className="wb-field">
              <label htmlFor="wb-new-ans">
                {createTemplate === "recovery"
                  ? "Verified Recovery Attempt 2 (Learn 1.25x)"
                  : "Verified Target Answer (Learn 1.0x)"}
              </label>
              <textarea
                id="wb-new-ans"
                className="wb-turn-textarea"
                value={createAnswer}
                onChange={(e) => setCreateAnswer(e.target.value)}
                placeholder="Write the exact behavior the model should learn..."
                required
              />
            </div>

            <div className="wb-btn-group" style={{ justifyContent: "flex-end" }}>
              <button type="button" className="wb-btn" onClick={() => setCreateOpen(false)}>
                Cancel
              </button>
              <button type="submit" className="wb-btn is-primary" disabled={saving}>
                <CheckCircle2 size={13} />
                {saving ? "Creating & Verifying..." : "Create & Run Checks"}
              </button>
            </div>
          </form>
        </div>
      )}
    </div>
  );
}
