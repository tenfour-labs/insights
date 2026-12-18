import React, { useEffect, useMemo, useRef, useState } from "react";
import { AnimatePresence, motion, useReducedMotion } from "motion/react";
import { Check, ChevronRight, Infinity as InfinityIcon, RotateCcw, X, Zap } from "lucide-react";
import { shortModelTag } from "../brandAssets";

const CANONICAL_ORDER = ["minimal", "low", "medium", "high", "xhigh", "max", "ultra", "persistent"] as const;

export type EffortTierKey = "low" | "medium" | "high" | "xhigh" | "max" | "ultra" | "persistent";

export interface EffortMeta {
  key: EffortTierKey;
  label: string;
  shortLabel: string;
  usageNote?: string;
}

export function sortEffortsAscending(rawEfforts: string[]): string[] {
  const uniq = Array.from(new Set((rawEfforts || []).map((e) => e.toLowerCase().trim()).filter(Boolean)));
  if (uniq.length === 0) return ["low", "medium", "high", "max"];
  return uniq.sort((a, b) => {
    const ia = CANONICAL_ORDER.indexOf(a as (typeof CANONICAL_ORDER)[number]);
    const ib = CANONICAL_ORDER.indexOf(b as (typeof CANONICAL_ORDER)[number]);
    return (ia === -1 ? 99 : ia) - (ib === -1 ? 99 : ib);
  });
}

export function effortMeta(effort: string): EffortMeta {
  const e = (effort || "").toLowerCase().trim();
  if (e === "minimal" || e === "low") {
    return { key: "low", label: "Light", shortLabel: "LIGHT" };
  }
  if (e === "medium") {
    return { key: "medium", label: "Medium", shortLabel: "MED" };
  }
  if (e === "high") {
    return { key: "high", label: "High", shortLabel: "HIGH" };
  }
  if (e === "xhigh") {
    return {
      key: "xhigh",
      label: "Extra High",
      shortLabel: "XHIGH",
      usageNote: "Deep reasoning · higher token use",
    };
  }
  if (e === "max") {
    return {
      key: "max",
      label: "Max",
      shortLabel: "MAX",
      usageNote: "Maximum reasoning depth",
    };
  }
  if (e === "ultra") {
    return {
      key: "ultra",
      label: "Ultra",
      shortLabel: "ULTRA",
      usageNote: "Consumes usage limits faster",
    };
  }
  return {
    key: "persistent",
    label: "Persistent",
    shortLabel: "PERSIST",
    usageNote: "Consumes usage limits faster",
  };
}

/** Under-mascot compact pip gauge: stepped dots + distinct tags for XHIGH / MAX / ULTRA / ∞ PERSIST + independent ⚡ Fast Mode badge. */
export const EffortPips: React.FC<{
  efforts: string[];
  current: string;
  fastMode?: boolean;
}> = ({ efforts, current, fastMode = false }) => {
  const sorted = useMemo(() => sortEffortsAscending(efforts), [efforts]);
  const stepped = useMemo(() => sorted.filter((e) => e !== "persistent"), [sorted]);
  const curLower = (current || "").toLowerCase().trim();
  const isPersistent = curLower === "persistent";
  const curIdx = isPersistent
    ? stepped.length - 1
    : Math.max(0, stepped.indexOf(curLower));
  const meta = effortMeta(curLower);

  return (
    <span className={`tf-pips is-tier-${meta.key} ${fastMode ? "has-fast" : ""}`} aria-hidden="true">
      <span className="tf-pips-dots">
        {stepped.map((ef, idx) => (
          <i key={ef} className={idx <= curIdx ? "is-lit" : "is-off"} />
        ))}
      </span>
      <span className="tf-pips-tag mono">
        {isPersistent && <InfinityIcon size={10} strokeWidth={2.2} className="tf-pips-inf" />}
        <span>{meta.shortLabel}</span>
      </span>
      {fastMode && (
        <span className="tf-pips-fast" title="Fast mode active">
          <Zap size={10} fill="currentColor" strokeWidth={1.6} />
        </span>
      )}
    </span>
  );
};

// Deterministic drifting starlight sparks for Ultra (12 subtle stars) and Persistent (20 richer cosmic stars).
const ULTRA_STARS: ReadonlyArray<{ x: number; y: number; s: number; delay: number; dur: number }> = [
  { x: 7, y: 28, s: 2.0, delay: 0.0, dur: 2.9 },
  { x: 15, y: 66, s: 2.8, delay: 0.5, dur: 3.4 },
  { x: 23, y: 38, s: 1.8, delay: 1.1, dur: 2.6 },
  { x: 31, y: 74, s: 2.3, delay: 0.2, dur: 3.1 },
  { x: 39, y: 24, s: 2.6, delay: 0.8, dur: 2.8 },
  { x: 47, y: 58, s: 2.0, delay: 1.4, dur: 3.3 },
  { x: 55, y: 34, s: 3.0, delay: 0.3, dur: 2.7 },
  { x: 63, y: 72, s: 1.9, delay: 0.9, dur: 3.2 },
  { x: 71, y: 28, s: 2.4, delay: 1.6, dur: 2.5 },
  { x: 78, y: 62, s: 2.7, delay: 0.4, dur: 3.0 },
  { x: 85, y: 40, s: 2.1, delay: 1.2, dur: 2.8 },
  { x: 91, y: 68, s: 2.4, delay: 0.7, dur: 3.5 },
];

const PERSISTENT_STARS: ReadonlyArray<{ x: number; y: number; s: number; delay: number; dur: number; bright?: boolean }> = [
  { x: 6, y: 48, s: 3.2, delay: 0.0, dur: 2.8, bright: true },
  { x: 11, y: 32, s: 2.0, delay: 0.4, dur: 3.3 },
  { x: 16, y: 64, s: 4.4, delay: 0.9, dur: 3.0, bright: true },
  { x: 22, y: 42, s: 2.4, delay: 1.3, dur: 2.6 },
  { x: 27, y: 72, s: 3.6, delay: 0.2, dur: 3.2, bright: true },
  { x: 33, y: 26, s: 2.2, delay: 0.7, dur: 2.9 },
  { x: 38, y: 56, s: 3.0, delay: 1.5, dur: 3.4 },
  { x: 44, y: 34, s: 4.0, delay: 0.5, dur: 2.7, bright: true },
  { x: 49, y: 74, s: 2.2, delay: 1.1, dur: 3.1 },
  { x: 54, y: 46, s: 2.8, delay: 0.3, dur: 2.5 },
  { x: 59, y: 24, s: 3.4, delay: 1.0, dur: 3.0, bright: true },
  { x: 64, y: 68, s: 4.6, delay: 0.6, dur: 3.3, bright: true },
  { x: 69, y: 38, s: 2.1, delay: 1.4, dur: 2.8 },
  { x: 73, y: 58, s: 3.2, delay: 0.1, dur: 2.9 },
  { x: 78, y: 28, s: 2.5, delay: 0.8, dur: 3.2 },
  { x: 82, y: 70, s: 3.8, delay: 1.2, dur: 2.7, bright: true },
  { x: 86, y: 44, s: 2.3, delay: 0.4, dur: 3.0 },
  { x: 90, y: 60, s: 3.0, delay: 1.6, dur: 2.6 },
];

// 12 radial spark burst vectors when stepping UP into Extra High / Max / Ultra / Persistent.
const BURST_RAYS: ReadonlyArray<{ dx: number; dy: number; s: number; alt: boolean }> = [
  { dx: -28, dy: -16, s: 4.5, alt: false },
  { dx: -16, dy: -28, s: 3.5, alt: true },
  { dx: 0, dy: -31, s: 4.2, alt: false },
  { dx: 16, dy: -26, s: 3.8, alt: true },
  { dx: 29, dy: -14, s: 4.6, alt: false },
  { dx: 32, dy: 2, s: 3.8, alt: true },
  { dx: 26, dy: 18, s: 4.4, alt: false },
  { dx: 12, dy: 28, s: 4.0, alt: true },
  { dx: -4, dy: 30, s: 3.6, alt: false },
  { dx: -19, dy: 24, s: 4.2, alt: true },
  { dx: -30, dy: 12, s: 3.8, alt: false },
  { dx: -32, dy: -4, s: 3.6, alt: true },
];

export interface TenFourEffortCardProps {
  providerId: string;
  providerLabel: string;
  available: boolean;
  isLead: boolean;
  isTeamup: boolean;
  models: string[];
  requestedModel: string;
  defaultModel: string;
  efforts: string[];
  effort: string;
  defaultEffort: string;
  supportsFastMode: boolean;
  fastMode: boolean;
  defaultFastMode: boolean;
  role: string;
  accessMode: "read_only" | "worktree";
  worktreeName: string;
  assignmentBrief?: string;
  writableScope?: string;
  authTone: "jade" | "brass" | "idle";
  authText: string;
  onSelectModel: (model: string) => void;
  onSelectEffort: (effort: string) => void;
  onToggleFastMode: () => void;
  onResetDefaults: () => void;
  onChangeRole: (role: string) => void;
  onChangeAccess: (mode: "read_only" | "worktree") => void;
  onChangeWorktree: (wt: string) => void;
  onChangeAssignmentBrief?: (brief: string) => void;
  onChangeWritableScope?: (scope: string) => void;
  onPromoteLead: () => void;
  onClose: () => void;
}

/**
 * TenFour Labs v1.1 Model, Reasoning Effort & Fast Mode Level-Up Control.
 * - Stepped tactile slider for Light -> Medium -> High -> Extra High -> Max -> Ultra.
 * - Independent ⚡ Fast Mode toggle (never replaced by a flame symbol; orthogonal to every effort level).
 * - Codex-exclusive ∞ Persistent orb above Max/Ultra that fuses seamlessly into a full-width cosmic starfield bar.
 */
export const TenFourEffortCard: React.FC<TenFourEffortCardProps> = ({
  providerId,
  providerLabel,
  available,
  isLead,
  isTeamup,
  models,
  requestedModel,
  defaultModel,
  efforts,
  effort,
  defaultEffort,
  supportsFastMode,
  fastMode,
  defaultFastMode,
  role,
  accessMode,
  worktreeName,
  assignmentBrief = "",
  writableScope = "",
  authTone,
  authText,
  onSelectModel,
  onSelectEffort,
  onToggleFastMode,
  onResetDefaults,
  onChangeRole,
  onChangeAccess,
  onChangeWorktree,
  onChangeAssignmentBrief,
  onChangeWritableScope,
  onPromoteLead,
  onClose,
}) => {
  const reducedMotion = useReducedMotion();
  const sortedAll = useMemo(() => sortEffortsAscending(efforts), [efforts]);
  const hasPersistent = useMemo(() => sortedAll.includes("persistent"), [sortedAll]);
  const steppedEfforts = useMemo(
    () => sortedAll.filter((e) => e !== "persistent"),
    [sortedAll]
  );

  const curLower = (effort || "").toLowerCase().trim();
  const isPersistent = hasPersistent && curLower === "persistent";
  const currentStepIdx = isPersistent
    ? Math.max(0, steppedEfforts.length - 1)
    : Math.max(0, steppedEfforts.indexOf(curLower));
  const maxStepIdx = Math.max(1, steppedEfforts.length - 1);
  const progress = steppedEfforts.length <= 1 ? 1 : currentStepIdx / maxStepIdx;
  const meta = effortMeta(isPersistent ? "persistent" : steppedEfforts[currentStepIdx] || curLower);

  const [modelPickerOpen, setModelPickerOpen] = useState(false);
  const [dragging, setDragging] = useState(false);
  const [stepDir, setStepDir] = useState<1 | -1>(1);
  const [burstKey, setBurstKey] = useState(0);
  const [burstOnOrb, setBurstOnOrb] = useState(false);
  const [subHint, setSubHint] = useState<string | null>(null);
  const [resetSpinning, setResetSpinning] = useState(false);

  const trackRef = useRef<HTMLDivElement | null>(null);
  const prevRankRef = useRef<number>(
    isPersistent ? steppedEfforts.length : currentStepIdx
  );
  const lastSteppedRef = useRef<string>(
    !isPersistent && steppedEfforts[currentStepIdx]
      ? steppedEfforts[currentStepIdx]
      : steppedEfforts[steppedEfforts.length - 1] || "max"
  );
  const hintTimerRef = useRef<number | null>(null);

  useEffect(() => {
    return () => {
      if (hintTimerRef.current !== null) window.clearTimeout(hintTimerRef.current);
    };
  }, []);

  useEffect(() => {
    prevRankRef.current = isPersistent ? steppedEfforts.length : currentStepIdx;
    if (!isPersistent && steppedEfforts[currentStepIdx]) {
      lastSteppedRef.current = steppedEfforts[currentStepIdx];
    }
  }, [isPersistent, currentStepIdx, steppedEfforts]);

  const flashHint = (text: string | null, ms = 1800) => {
    if (hintTimerRef.current !== null) window.clearTimeout(hintTimerRef.current);
    setSubHint(text);
    if (text) {
      hintTimerRef.current = window.setTimeout(() => {
        setSubHint(null);
      }, ms);
    }
  };

  const commitSteppedIndex = (nextIdx: number) => {
    if (!available || steppedEfforts.length === 0) return;
    const clamped = Math.max(0, Math.min(steppedEfforts.length - 1, nextIdx));
    if (!isPersistent && clamped === prevRankRef.current) return;
    const dir: 1 | -1 = clamped > prevRankRef.current ? 1 : -1;
    setStepDir(dir);
    prevRankRef.current = clamped;

    const nextEffort = steppedEfforts[clamped];
    lastSteppedRef.current = nextEffort;
    const nextMeta = effortMeta(nextEffort);
    onSelectEffort(nextEffort);

    if (dir > 0 && (nextMeta.key === "xhigh" || nextMeta.key === "max" || nextMeta.key === "ultra")) {
      setBurstOnOrb(false);
      setBurstKey((k) => k + 1);
    }
    flashHint(nextMeta.usageNote || null, 1900);
  };

  const handleTogglePersistent = () => {
    if (!available || !hasPersistent) return;
    if (isPersistent) {
      setStepDir(-1);
      const back = lastSteppedRef.current || steppedEfforts[steppedEfforts.length - 1] || "max";
      const backIdx = Math.max(0, steppedEfforts.indexOf(back));
      prevRankRef.current = backIdx;
      onSelectEffort(steppedEfforts[backIdx] || "max");
      flashHint(null);
    } else {
      setStepDir(1);
      prevRankRef.current = steppedEfforts.length;
      onSelectEffort("persistent");
      setBurstOnOrb(true);
      setBurstKey((k) => k + 1);
      flashHint("Consumes usage limits faster", 2100);
    }
  };

  const handleFastModeClick = () => {
    if (!available || !supportsFastMode) return;
    const nextFast = !fastMode;
    onToggleFastMode();
    flashHint(nextFast ? "Fast mode on · 2x speed" : "Fast mode off", 1500);
  };

  const idxFromClientX = (clientX: number): number => {
    const el = trackRef.current;
    if (!el || steppedEfforts.length <= 1) return 0;
    const rect = el.getBoundingClientRect();
    const pad = 18;
    const usable = Math.max(1, rect.width - pad * 2);
    const ratio = Math.max(0, Math.min(1, (clientX - rect.left - pad) / usable));
    return Math.round(ratio * (steppedEfforts.length - 1));
  };

  const handleTrackPointerDown = (e: React.PointerEvent<HTMLDivElement>) => {
    if (!available) return;
    e.preventDefault();
    e.currentTarget.setPointerCapture(e.pointerId);
    setDragging(true);
    commitSteppedIndex(idxFromClientX(e.clientX));
  };

  const handleTrackPointerMove = (e: React.PointerEvent<HTMLDivElement>) => {
    if (!dragging || !available) return;
    commitSteppedIndex(idxFromClientX(e.clientX));
  };

  const handleTrackPointerUp = (e: React.PointerEvent<HTMLDivElement>) => {
    if (!dragging) return;
    setDragging(false);
    try {
      e.currentTarget.releasePointerCapture(e.pointerId);
    } catch {
      // Ignore if pointer already released
    }
  };

  const isAtDefaults =
    requestedModel === defaultModel &&
    curLower === defaultEffort.toLowerCase() &&
    (!supportsFastMode || fastMode === defaultFastMode);

  const handleReset = () => {
    if (!available) return;
    setResetSpinning(true);
    onResetDefaults();
    flashHint(null);
    window.setTimeout(() => setResetSpinning(false), 320);
  };

  // Show starlight inside the stepped bar on Ultra (and on Max only if Max is the model's ceiling without Ultra/Persistent)
  const hasUltraOrPersistent = sortedAll.includes("ultra") || hasPersistent;
  const showSteppedStars =
    !isPersistent &&
    !reducedMotion &&
    (meta.key === "ultra" || (meta.key === "max" && !hasUltraOrPersistent));

  return (
    <motion.div
      className={`tf-popover tf-dial-card is-tier-${meta.key} ${fastMode ? "is-fast-on" : ""}`}
      role="dialog"
      aria-label={`${providerLabel} model and effort`}
      initial={reducedMotion ? { opacity: 0 } : { opacity: 0, transform: "translateX(-50%) translateY(-6px) scale(0.96)" }}
      animate={reducedMotion ? { opacity: 1 } : { opacity: 1, transform: "translateX(-50%) translateY(0px) scale(1)" }}
      exit={reducedMotion ? { opacity: 0 } : { opacity: 0, transform: "translateX(-50%) translateY(-4px) scale(0.97)" }}
      transition={{ duration: 0.18, ease: [0.23, 1, 0.32, 1] }}
    >
      <AnimatePresence mode="wait" initial={false}>
        {modelPickerOpen ? (
          <motion.div
            key="model-list"
            className="tf-dial-models"
            initial={reducedMotion ? { opacity: 0 } : { opacity: 0, transform: "translateY(6px)" }}
            animate={{ opacity: 1, transform: "translateY(0px)" }}
            exit={reducedMotion ? { opacity: 0 } : { opacity: 0, transform: "translateY(-4px)" }}
            transition={{ duration: 0.16, ease: [0.23, 1, 0.32, 1] }}
          >
            <div className="tf-dial-models-head">
              <button
                type="button"
                className="tf-dial-back"
                onClick={() => setModelPickerOpen(false)}
              >
                ← {providerLabel} models
              </button>
              <button type="button" className="tf-iconbtn" aria-label="Close" onClick={onClose}>
                <X size={14} />
              </button>
            </div>
            <div className="tf-dial-model-items" role="listbox" aria-label={`${providerLabel} models`}>
              {models.map((m) => {
                const selected = m === requestedModel;
                return (
                  <button
                    key={m}
                    type="button"
                    role="option"
                    aria-selected={selected}
                    className={`tf-dial-model-item ${selected ? "is-selected" : ""}`}
                    onClick={() => {
                      onSelectModel(m);
                      setModelPickerOpen(false);
                    }}
                  >
                    <span className="tf-dial-model-name">{shortModelTag(m)}</span>
                    {shortModelTag(m) !== m && <span className="tf-dial-model-slug mono">{m}</span>}
                    {selected && <Check size={14} strokeWidth={2.2} className="tf-dial-model-chk" />}
                  </button>
                );
              })}
            </div>
          </motion.div>
        ) : (
          <motion.div
            key="power-dial"
            className="tf-dial-body"
            initial={reducedMotion ? { opacity: 0 } : { opacity: 0, transform: "translateY(-4px)" }}
            animate={{ opacity: 1, transform: "translateY(0px)" }}
            exit={reducedMotion ? { opacity: 0 } : { opacity: 0, transform: "translateY(4px)" }}
            transition={{ duration: 0.16, ease: [0.23, 1, 0.32, 1] }}
          >
            {/* Header row: Independent Fast Mode ⚡ | Animated Effort Title + Model Trigger | Reset + Close */}
            <div className="tf-dial-head">
              {supportsFastMode ? (
                <button
                  type="button"
                  className={`tf-dial-ic-btn tf-dial-fast ${fastMode ? "is-on" : ""}`}
                  disabled={!available}
                  onClick={handleFastModeClick}
                  aria-pressed={fastMode}
                  aria-label={fastMode ? "Fast mode on (2x speed). Click to turn off." : "Fast mode off. Click to enable 2x speed."}
                >
                  <Zap
                    size={16}
                    strokeWidth={fastMode ? 1.6 : 1.85}
                    fill={fastMode ? "currentColor" : "none"}
                  />
                </button>
              ) : (
                <span className="tf-dial-head-spacer" aria-hidden="true" />
              )}

              <button
                type="button"
                className="tf-dial-center-btn"
                disabled={!available || models.length <= 1}
                onClick={() => setModelPickerOpen(true)}
                aria-label={`Effort ${meta.label}. Model ${requestedModel}. Click to switch model.`}
              >
                <div className="tf-dial-effort-slot">
                  <AnimatePresence mode="popLayout" initial={false}>
                    <motion.span
                      key={meta.label}
                      className={`tf-dial-effort-label is-tier-${meta.key}`}
                      initial={
                        reducedMotion
                          ? { opacity: 0 }
                          : { opacity: 0, transform: `translateY(${stepDir > 0 ? 10 : -10}px)` }
                      }
                      animate={{ opacity: 1, transform: "translateY(0px)" }}
                      exit={
                        reducedMotion
                          ? { opacity: 0 }
                          : { opacity: 0, transform: `translateY(${stepDir > 0 ? -10 : 10}px)` }
                      }
                      transition={{ duration: 0.18, ease: [0.23, 1, 0.32, 1] }}
                    >
                      {meta.label}
                    </motion.span>
                  </AnimatePresence>
                </div>

                <div className="tf-dial-sub-slot">
                  <AnimatePresence mode="wait" initial={false}>
                    {subHint ? (
                      <motion.span
                        key={subHint}
                        className="tf-dial-hint"
                        initial={{ opacity: 0 }}
                        animate={{ opacity: 1 }}
                        exit={{ opacity: 0 }}
                        transition={{ duration: 0.16 }}
                      >
                        {subHint}
                      </motion.span>
                    ) : (
                      <motion.span
                        key="model"
                        className="tf-dial-model-trigger mono"
                        initial={{ opacity: 0 }}
                        animate={{ opacity: 1 }}
                        exit={{ opacity: 0 }}
                        transition={{ duration: 0.16 }}
                      >
                        <span>{shortModelTag(requestedModel)}</span>
                        {models.length > 1 && <ChevronRight size={13} strokeWidth={1.9} />}
                      </motion.span>
                    )}
                  </AnimatePresence>
                </div>
              </button>

              <div className="tf-dial-head-right">
                <button
                  type="button"
                  className={`tf-dial-ic-btn ${resetSpinning ? "is-spinning" : ""}`}
                  disabled={!available || isAtDefaults}
                  onClick={handleReset}
                  aria-label="Reset model, effort, and fast mode to default"
                >
                  <RotateCcw size={14} strokeWidth={1.8} />
                </button>
                <button type="button" className="tf-dial-ic-btn" aria-label="Close" onClick={onClose}>
                  <X size={14} strokeWidth={1.8} />
                </button>
              </div>
            </div>

            {/* Tactile Stepped Track + Codex-Exclusive ∞ Persistent Fusion Layer */}
            <div className={`tf-dial-track-row ${isPersistent ? "is-persistent" : ""} ${hasPersistent ? "has-persistent" : ""}`}>
              {/* Unified Cosmic Persistent Starfield Bar: expands right-to-left out of the ∞ orb purely on GPU clip-path */}
              {hasPersistent && (
                <div
                  className={`tf-dial-persistent-bar ${isPersistent ? "is-active" : ""}`}
                  aria-hidden={!isPersistent}
                  onPointerDown={(e) => {
                    if (!isPersistent || !available) return;
                    // Clicking the left/body area of the persistent bar cleanly drops back to the tapped stepped notch
                    commitSteppedIndex(idxFromClientX(e.clientX));
                  }}
                >
                  {isPersistent && !reducedMotion && (
                    <div className="tf-dial-stars is-persistent" aria-hidden="true">
                      {PERSISTENT_STARS.map((st, idx) => (
                        <span
                          key={idx}
                          className={`tf-dial-star ${st.bright ? "is-bright" : ""}`}
                          style={
                            {
                              left: `${st.x}%`,
                              top: `${st.y}%`,
                              width: `${st.s}px`,
                              height: `${st.s}px`,
                              animationDelay: `${st.delay}s`,
                              animationDuration: `${st.dur}s`,
                            } as React.CSSProperties
                          }
                        />
                      ))}
                    </div>
                  )}
                </div>
              )}

              <div
                ref={trackRef}
                role="slider"
                tabIndex={available ? 0 : -1}
                aria-label={`${providerLabel} reasoning effort`}
                aria-valuemin={0}
                aria-valuemax={sortedAll.length - 1}
                aria-valuenow={isPersistent ? sortedAll.length - 1 : currentStepIdx}
                aria-valuetext={`${meta.label} (${curLower})`}
                className={`tf-dial-track is-tier-${meta.key} ${dragging ? "is-dragging" : ""} ${isPersistent ? "is-hidden-under-persistent" : ""}`}
                style={{ "--p": progress } as React.CSSProperties}
                onPointerDown={handleTrackPointerDown}
                onPointerMove={handleTrackPointerMove}
                onPointerUp={handleTrackPointerUp}
                onPointerCancel={handleTrackPointerUp}
                onKeyDown={(e) => {
                  if (!available) return;
                  if (e.key === "ArrowRight" || e.key === "ArrowUp") {
                    e.preventDefault();
                    if (!isPersistent && currentStepIdx === steppedEfforts.length - 1 && hasPersistent) {
                      handleTogglePersistent();
                    } else if (!isPersistent) {
                      commitSteppedIndex(currentStepIdx + 1);
                    }
                  } else if (e.key === "ArrowLeft" || e.key === "ArrowDown") {
                    e.preventDefault();
                    if (isPersistent) {
                      commitSteppedIndex(steppedEfforts.length - 1);
                    } else {
                      commitSteppedIndex(currentStepIdx - 1);
                    }
                  } else if (e.key === "Home") {
                    e.preventDefault();
                    commitSteppedIndex(0);
                  } else if (e.key === "End") {
                    e.preventDefault();
                    if (hasPersistent) {
                      if (!isPersistent) handleTogglePersistent();
                    } else {
                      commitSteppedIndex(steppedEfforts.length - 1);
                    }
                  }
                }}
              >
                {/* Stepped chromatic fill clipped purely on GPU via clip-path */}
                <div className="tf-dial-fill-clip">
                  <div className={`tf-dial-fill is-tier-${meta.key}`}>
                    {showSteppedStars && (
                      <div className="tf-dial-stars" aria-hidden="true">
                        {ULTRA_STARS.map((st, idx) => (
                          <span
                            key={idx}
                            className="tf-dial-star"
                            style={
                              {
                                left: `${st.x}%`,
                                top: `${st.y}%`,
                                width: `${st.s}px`,
                                height: `${st.s}px`,
                                animationDelay: `${st.delay}s`,
                                animationDuration: `${st.dur}s`,
                              } as React.CSSProperties
                            }
                          />
                        ))}
                      </div>
                    )}
                  </div>
                </div>

                {/* Stepped notch dots */}
                <div className="tf-dial-notches" aria-hidden="true">
                  {steppedEfforts.map((ef, idx) => (
                    <span
                      key={ef}
                      className={`tf-dial-notch ${idx < currentStepIdx ? "is-passed" : idx === currentStepIdx ? "is-cur" : ""}`}
                    />
                  ))}
                </div>

                {/* Tactile white thumb translated purely via GPU transform + radial spark burst */}
                <div className="tf-dial-thumb-rail" aria-hidden="true">
                  <div className="tf-dial-thumb-slide">
                    <div className="tf-dial-thumb-anchor">
                      {burstKey > 0 && !burstOnOrb && !reducedMotion && (
                        <span key={burstKey} className={`tf-dial-burst is-tier-${meta.key}`}>
                          {BURST_RAYS.map((ray, i) => (
                            <i
                              key={i}
                              className={ray.alt ? "is-alt" : ""}
                              style={
                                {
                                  "--dx": `${ray.dx}px`,
                                  "--dy": `${ray.dy}px`,
                                  width: `${ray.s}px`,
                                  height: `${ray.s}px`,
                                } as React.CSSProperties
                              }
                            />
                          ))}
                        </span>
                      )}
                      <span className="tf-dial-thumb" />
                    </div>
                  </div>
                </div>
              </div>

              {/* Codex-exclusive ∞ Persistent Orb (sits ABOVE Max/Ultra; fuses seamlessly with the bar when active) */}
              {hasPersistent && (
                <div className="tf-dial-orb-wrap">
                  {burstKey > 0 && burstOnOrb && !reducedMotion && (
                    <span key={burstKey} className="tf-dial-burst is-tier-persistent" aria-hidden="true">
                      {BURST_RAYS.map((ray, i) => (
                        <i
                          key={i}
                          className={ray.alt ? "is-alt" : ""}
                          style={
                            {
                              "--dx": `${ray.dx}px`,
                              "--dy": `${ray.dy}px`,
                              width: `${ray.s}px`,
                              height: `${ray.s}px`,
                            } as React.CSSProperties
                          }
                        />
                      ))}
                    </span>
                  )}
                  <button
                    type="button"
                    className={`tf-dial-orb ${isPersistent ? "is-persistent-active" : ""}`}
                    disabled={!available}
                    aria-pressed={isPersistent}
                    aria-label={
                      isPersistent
                        ? "Persistent reasoning active (above Max). Click to return to stepped effort."
                        : "Enable Persistent reasoning (Codex exclusive, above Max)"
                    }
                    onClick={handleTogglePersistent}
                  >
                    <InfinityIcon size={17} strokeWidth={2.15} />
                  </button>
                </div>
              )}
            </div>

            {/* Subtle stepped tier caption row (plus ∞ PERSIST button aligned beneath the orb on Codex) */}
            <div className={`tf-dial-steps-labels mono ${hasPersistent ? "has-persistent" : ""}`}>
              <div className="tf-dial-steps-track-labels">
                {steppedEfforts.map((ef, idx) => {
                  const em = effortMeta(ef);
                  const active = !isPersistent && idx === currentStepIdx;
                  return (
                    <button
                      key={ef}
                      type="button"
                      tabIndex={-1}
                      className={`tf-dial-step-lbl ${active ? `is-active is-tier-${em.key}` : ""}`}
                      onClick={() => commitSteppedIndex(idx)}
                    >
                      {em.shortLabel}
                    </button>
                  );
                })}
              </div>
              {hasPersistent && (
                <button
                  type="button"
                  tabIndex={-1}
                  className={`tf-dial-step-lbl tf-dial-step-persist ${isPersistent ? "is-active is-tier-persistent" : ""}`}
                  onClick={handleTogglePersistent}
                >
                  ∞
                </button>
              )}
            </div>

            {/* Compact agent options (Teamup Role, Mandate Brief & Lead only when >1 model selected) */}
            <div className="tf-dial-meta">
              {isTeamup && (
                <div className="tf-dial-meta-row">
                  <label className="k" htmlFor={`nc-role-${providerId}`}>Role</label>
                  <input
                    id={`nc-role-${providerId}`}
                    type="text"
                    className="tf-field"
                    value={isLead ? "Orchestrator" : role}
                    disabled={!available || isLead}
                    onChange={(e) => onChangeRole(e.target.value)}
                  />
                </div>
              )}

              {isTeamup && onChangeAssignmentBrief && (
                <div className="tf-dial-meta-row is-top">
                  <label className="k" htmlFor={`nc-brief-${providerId}`}>Brief</label>
                  <textarea
                    id={`nc-brief-${providerId}`}
                    rows={2}
                    className="tf-field"
                    value={assignmentBrief}
                    disabled={!available}
                    placeholder="Optional mandate for this agent…"
                    onChange={(e) => onChangeAssignmentBrief(e.target.value)}
                  />
                </div>
              )}

              <div className="tf-dial-meta-row">
                <span className="k">Access</span>
                <div className="tf-seg nc-access" role="group" aria-label="Access">
                  <button
                    type="button"
                    aria-pressed={accessMode === "read_only"}
                    disabled={!available}
                    onClick={() => onChangeAccess("read_only")}
                  >
                    Read only
                  </button>
                  <button
                    type="button"
                    aria-pressed={accessMode === "worktree"}
                    disabled={!available}
                    onClick={() => onChangeAccess("worktree")}
                  >
                    Worktree
                  </button>
                </div>
              </div>

              {accessMode === "worktree" && (
                <div className="tf-dial-meta-row">
                  <label className="k" htmlFor={`nc-wt-${providerId}`}>Worktree</label>
                  <input
                    id={`nc-wt-${providerId}`}
                    type="text"
                    className="tf-field mono"
                    value={worktreeName}
                    disabled={!available}
                    onChange={(e) => onChangeWorktree(e.target.value)}
                  />
                </div>
              )}

              {isTeamup && accessMode === "worktree" && onChangeWritableScope && (
                <div className="tf-dial-meta-row">
                  <label className="k" htmlFor={`nc-scope-${providerId}`}>Scope</label>
                  <input
                    id={`nc-scope-${providerId}`}
                    type="text"
                    className="tf-field mono"
                    value={writableScope}
                    disabled={!available}
                    placeholder="Optional path, e.g. v2/inspector/"
                    onChange={(e) => onChangeWritableScope(e.target.value)}
                  />
                </div>
              )}

              <div className="tf-dial-meta-row">
                <span className="k">Auth</span>
                <span className="v nc-auth">
                  <span className={`tf-dot is-${authTone}`} />
                  <span>{authText}</span>
                </span>
              </div>

              {isTeamup && available && !isLead && (
                <button type="button" className="tf-btn nc-make-lead" onClick={onPromoteLead}>
                  Make lead
                </button>
              )}
            </div>
          </motion.div>
        )}
      </AnimatePresence>
    </motion.div>
  );
};
