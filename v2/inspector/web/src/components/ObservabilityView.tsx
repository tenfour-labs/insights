import React, { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { Eye, EyeOff, RefreshCw, X } from "lucide-react";
import { fetchObservability } from "../api";
import type { ObservabilityFrictionDetector, ObservabilityResponse } from "../types";
import { WarehouseSetupPanel } from "./ErrorBoundary";
import { fmtNum, fmtTs } from "./Stamps";
import { Tip } from "./Tooltip";

interface Props {
  showLabels?: boolean;
  onOpenTeamup: (rootId?: string | null) => void;
  onOpenLogsForDay?: (day: string, provider?: "codex") => void;
  onQueryMs?: (ms: number) => void;
  onWatchdogAlertChange?: (alert: boolean) => void;
  onRefreshMeta?: () => Promise<unknown> | void;
}

type CostRoot = ObservabilityResponse["costIntelligence"]["roots"][number];

interface MetricWindow {
  scope: string;
  windowDays: number | null;
}

/** Fields the engine added after types.ts was written. All optional so an older server still renders. */
type ActivityData = ObservabilityResponse & {
  metricWindows?: Record<string, MetricWindow>;
  costIntelligence: ObservabilityResponse["costIntelligence"] & {
    rootsByCost?: CostRoot[];
    unknownCostRoots?: number;
  };
  waitAndReturnLag: ObservabilityResponse["waitAndReturnLag"] & {
    agentWaitBoundsSecs?: number[];
    returnLagBoundsSecs?: number[];
  };
  reasoningWatchdog: ObservabilityResponse["reasoningWatchdog"] & {
    modelCliRowsTotal?: number;
  };
};

type Subject = "focus" | "codex" | "wait" | "spend" | "checks";

interface EvidenceState {
  subject: Subject;
  detectorId?: string;
  rootId?: string;
}

const WINDOWS = [7, 14, 30] as const;
const SUBJECTS: Subject[] = ["focus", "codex", "wait", "spend", "checks"];
const DAY_MS = 86_400_000;
const STALE_AFTER_MS = 5 * 60_000;
const AXIS_MAX_SECS = 28_800;
const AXIS_TICKS: Array<[number, string]> = [
  [1, "1s"],
  [10, "10s"],
  [60, "1m"],
  [600, "10m"],
  [3600, "1h"],
  [AXIS_MAX_SECS, "8h"],
];
/** Alerts with these codes restate a table row or the drift lines, so they mark that place and are not listed again. */
const ROW_ALERT_CODE = "codex_reasoning_summary_drop";
const DRIFT_ALERT_CODE = "models_cache_summary_settings";
/** Detectors that already have a chart row of their own. */
const CHARTED_DETECTORS = new Set(["reasoning_summary_coverage", "return_lag_tax"]);
const SECTION_ORDER: Record<Subject, string[]> = {
  codex: ["models", "drift", "detectors", "spend", "wait", "focus", "capture", "warehouse"],
  spend: ["spend", "detectors", "models", "drift", "wait", "focus", "capture", "warehouse"],
  checks: ["detectors", "capture", "models", "drift", "spend", "wait", "focus", "warehouse"],
  focus: ["focus", "detectors", "capture", "wait", "models", "drift", "spend", "warehouse"],
  wait: ["wait", "detectors", "focus", "models", "drift", "spend", "capture", "warehouse"],
};

const UNKNOWN = "Unknown";
const NOT_SET = "not set";

function isNum(v: unknown): v is number {
  return typeof v === "number" && Number.isFinite(v);
}

function fmtBytes(bytes: number | null | undefined): string {
  if (!isNum(bytes)) return UNKNOWN;
  if (bytes >= 1e9) return `${(bytes / 1e9).toFixed(2)} GB`;
  if (bytes >= 1e6) return `${(bytes / 1e6).toFixed(1)} MB`;
  if (bytes >= 1e3) return `${(bytes / 1e3).toFixed(1)} KB`;
  return `${bytes} B`;
}

function fmtUsd(val: number | null | undefined): string {
  if (!isNum(val)) return UNKNOWN;
  if (val >= 1 || val === 0) {
    return `$${val.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
  }
  return `$${val.toFixed(4)}`;
}

function fmtSecs(secs: number | null | undefined): string {
  if (!isNum(secs)) return UNKNOWN;
  if (secs < 60) return `${secs.toFixed(0)}s`;
  if (secs < 3600) return `${(secs / 60).toFixed(1)}m`;
  return `${(secs / 3600).toFixed(1)}h`;
}

function fmtMs(ms: number | null | undefined): string {
  if (!isNum(ms)) return UNKNOWN;
  if (ms < 1000) return `${Math.round(ms)} ms`;
  if (ms < 60_000) return `${(ms / 1000).toFixed(1)} s`;
  if (ms < 3_600_000) return `${(ms / 60_000).toFixed(1)} min`;
  return `${(ms / 3_600_000).toFixed(1)} h`;
}

function fmtPct(pct: number | null | undefined): string {
  return isNum(pct) ? `${pct}%` : UNKNOWN;
}

function fmtHours(h: number | null | undefined): string {
  return isNum(h) ? `${h.toFixed(1)}h` : UNKNOWN;
}

function fmtMinutes(min: number | null | undefined): string {
  if (!isNum(min)) return UNKNOWN;
  return min >= 60 ? `${(min / 60).toFixed(1)}h` : `${Math.round(min)}m`;
}

function clockTime(iso: string | null | undefined): string {
  if (!iso) return UNKNOWN;
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return UNKNOWN;
  return d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", hour12: false });
}

function maskLabel(raw: string | null | undefined, cameraSafe: boolean, fallback = "masked"): string {
  if (!raw) return "";
  if (!cameraSafe) return raw;
  if (raw.includes("/")) {
    const parts = raw.split("/").filter(Boolean);
    return `~/${fallback}/${parts[parts.length - 1] || fallback}`;
  }
  if (raw.length > 12) return `${raw.slice(0, 5)}...${raw.slice(-3)}`;
  return `[${fallback}]`;
}

/** Position of a duration on the 1 s to 8 h log axis, in percent. */
function logPos(secs: number): number {
  const clamped = Math.max(1, Math.min(AXIS_MAX_SECS, secs));
  return (Math.log10(clamped) / Math.log10(AXIS_MAX_SECS)) * 100;
}

/** Every UTC calendar day the window touches, oldest first. The engine keys its series by UTC day. */
function windowDayKeys(generatedAtUtc: string, windowDays: number): string[] {
  const parsed = new Date(generatedAtUtc).getTime();
  const endMs = Number.isNaN(parsed) ? Date.now() : parsed;
  const start = new Date(endMs - windowDays * DAY_MS);
  const end = new Date(endMs);
  const first = Date.UTC(start.getUTCFullYear(), start.getUTCMonth(), start.getUTCDate());
  const last = Date.UTC(end.getUTCFullYear(), end.getUTCMonth(), end.getUTCDate());
  const out: string[] = [];
  for (let t = first; t <= last; t += DAY_MS) out.push(new Date(t).toISOString().slice(0, 10));
  return out;
}

function statusTone(status: string): "is-crimson" | "is-brass" | "is-jade" {
  if (status === "alert") return "is-crimson";
  if (status === "warn" || status === "drift") return "is-brass";
  return "is-jade";
}

function statusWord(status: string): string {
  if (status === "alert") return "alert";
  if (status === "warn" || status === "drift") return "needs a look";
  return "clear";
}

function readInitialEvidence(): EvidenceState | null {
  try {
    const raw = new URLSearchParams(window.location.search).get("evidence");
    if (raw && (SUBJECTS as string[]).includes(raw)) return { subject: raw as Subject };
  } catch {
    // Ignore query parse issues
  }
  return null;
}

export const ObservabilityView: React.FC<Props> = ({
  onOpenTeamup,
  onOpenLogsForDay,
  onQueryMs,
  onWatchdogAlertChange,
  onRefreshMeta,
}) => {
  const [days, setDays] = useState<number>(14);
  const [snapshot, setSnapshot] = useState<ActivityData | null>(null);
  // Before the warehouse is built the server answers { ok, warehouseReady: false, empty: true, days }
  // and nothing else. `data` stays null then, so no chart reads a field that is absent.
  const warehouseEmpty = snapshot != null && (snapshot.warehouseReady === false || snapshot.empty === true);
  const data = warehouseEmpty ? null : snapshot;
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [cameraSafe, setCameraSafe] = useState(false);
  const [evidence, setEvidence] = useState<EvidenceState | null>(readInitialEvidence);
  const [nowMs, setNowMs] = useState(() => Date.now());
  const [hoveredFocusDay, setHoveredFocusDay] = useState<string | null>(null);
  const [hoveredCovDay, setHoveredCovDay] = useState<string | null>(null);
  const [hoveredWaitLabel, setHoveredWaitLabel] = useState<string | null>(null);
  const [hoveredSpendId, setHoveredSpendId] = useState<string | null>(null);

  const [chartEl, setChartEl] = useState<HTMLDivElement | null>(null);
  const [chartWidth, setChartWidth] = useState(0);

  const drawerRef = useRef<HTMLElement | null>(null);
  const closeBtnRef = useRef<HTMLButtonElement | null>(null);
  const triggerRef = useRef<HTMLElement | null>(null);
  const wasOpenRef = useRef(false);
  const activeLoadRef = useRef<AbortController | null>(null);
  const loadSeqRef = useRef(0);

  const load = useCallback(
    async (windowDays: number, refresh: boolean) => {
      activeLoadRef.current?.abort();
      const ac = new AbortController();
      activeLoadRef.current = ac;
      const seq = ++loadSeqRef.current;
      setLoading(true);
      setError(null);
      try {
        const res = (await fetchObservability(windowDays, refresh, ac.signal)) as ActivityData;
        if (seq !== loadSeqRef.current || ac.signal.aborted) return;
        setSnapshot(res);
        setNowMs(Date.now());
        if (typeof res.queryMs === "number") onQueryMs?.(res.queryMs);
        onWatchdogAlertChange?.(res.reasoningWatchdog?.status === "alert");
      } catch (e) {
        if (seq === loadSeqRef.current && (e as Error).name !== "AbortError") setError(String(e));
      } finally {
        if (seq === loadSeqRef.current && !ac.signal.aborted) setLoading(false);
      }
    },
    [onQueryMs, onWatchdogAlertChange]
  );

  useEffect(() => {
    void load(days, false);
    return () => {
      activeLoadRef.current?.abort();
    };
  }, [days, load]);

  // Day labels and dollar labels print only where they fit, so the chart's real width is measured.
  useLayoutEffect(() => {
    if (!chartEl) return;
    const measure = () => {
      const cs = window.getComputedStyle(chartEl);
      setChartWidth(
        Math.max(0, chartEl.clientWidth - parseFloat(cs.paddingLeft) - parseFloat(cs.paddingRight))
      );
    };
    measure();
    const ro = new ResizeObserver(measure);
    ro.observe(chartEl);
    return () => ro.disconnect();
  }, [chartEl]);

  // The view does not poll. A slow clock lets it say when the snapshot on screen has aged.
  useEffect(() => {
    const id = window.setInterval(() => setNowMs(Date.now()), 30_000);
    return () => window.clearInterval(id);
  }, []);

  const openEvidence = useCallback((next: EvidenceState) => {
    if (!wasOpenRef.current && document.activeElement instanceof HTMLElement) {
      triggerRef.current = document.activeElement;
    }
    setEvidence(next);
  }, []);

  const closeEvidence = useCallback(() => {
    setEvidence(null);
    const el = triggerRef.current;
    triggerRef.current = null;
    if (el && document.contains(el)) el.focus();
  }, []);

  const evidenceOpen = evidence !== null;
  const evidenceSubject = evidence?.subject;
  const evidenceDetector = evidence?.detectorId;
  const evidenceRoot = evidence?.rootId;

  useEffect(() => {
    if (evidenceOpen && !wasOpenRef.current) closeBtnRef.current?.focus();
    wasOpenRef.current = evidenceOpen;
  }, [evidenceOpen]);

  useEffect(() => {
    if (!evidenceOpen) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") closeEvidence();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [evidenceOpen, closeEvidence]);

  useEffect(() => {
    const drawer = drawerRef.current;
    if (!drawer || !evidenceSubject) return;
    // The chosen subject's section leads the drawer, so the top is the right place to land.
    drawer.scrollTop = 0;
  }, [evidenceSubject, evidenceDetector, evidenceRoot]);

  const att = data?.attention;
  const lag = data?.waitAndReturnLag;
  const wd = data?.reasoningWatchdog;
  const cap = data?.dailyCapture;
  const cost = data?.costIntelligence;
  // Only Teamup runs carry a price. Zero runs means nothing was measured, so no dollar figure is shown.
  const spendFigure = !cost?.available ? UNKNOWN : cost.rootsCount > 0 ? fmtUsd(cost.totalDedupedCostUsd) : "No runs";
  const windowDays = data?.windowDays ?? days;

  const dayKeys = useMemo(
    () => (data ? windowDayKeys(data.generatedAtUtc, data.windowDays) : []),
    [data]
  );

  const focusByDay = useMemo(() => {
    const map = new Map<string, { attendedHours: number; switches: number }>();
    for (const d of att?.dailyFocus || []) map.set(d.day, d);
    return map;
  }, [att]);

  const maxFocusHours = useMemo(
    () => Math.max(0, ...(att?.dailyFocus || []).map((d) => d.attendedHours)),
    [att]
  );

  /** Coverage rows arrive per day and model. The chart draws one bar per day; the table keeps the models. */
  const coverage = useMemo(() => {
    const byDay = new Map<string, { blocks: number; withSummary: number }>();
    for (const row of wd?.dailyCoverage || []) {
      const cur = byDay.get(row.day) || { blocks: 0, withSummary: 0 };
      cur.blocks += row.reasoningBlocks;
      cur.withSummary += row.withSummary;
      byDay.set(row.day, cur);
    }
    const firstKey = dayKeys[0];
    const earlier = { blocks: 0, withSummary: 0, days: 0 };
    if (firstKey) {
      for (const [day, v] of byDay) {
        if (day < firstKey) {
          earlier.blocks += v.blocks;
          earlier.withSummary += v.withSummary;
          earlier.days += 1;
        }
      }
    }
    let maxBlocks = earlier.blocks;
    for (const key of dayKeys) maxBlocks = Math.max(maxBlocks, byDay.get(key)?.blocks || 0);
    return { byDay, earlier, maxBlocks };
  }, [wd, dayKeys]);

  const ledger = useMemo(() => {
    if (!cost) return null;
    const all: CostRoot[] =
      cost.rootsByCost ??
      [...cost.roots].sort((a, b) => {
        const av = isNum(a.dedupedCostUsd) ? a.dedupedCostUsd : -1;
        const bv = isNum(b.dedupedCostUsd) ? b.dedupedCostUsd : -1;
        return bv - av;
      });
    const total = isNum(cost.totalDedupedCostUsd) ? cost.totalDedupedCostUsd : 0;
    const priced = all.filter((r) => isNum(r.dedupedCostUsd) && r.dedupedCostUsd > 0);
    // Runs under half a percent of the total merge into one segment so the bar stays in proportion.
    const major = priced.filter((r) => total > 0 && (r.dedupedCostUsd as number) / total >= 0.005);
    const minor = priced.filter((r) => !major.includes(r));
    const minorSum = minor.reduce((s, r) => s + (r.dedupedCostUsd as number), 0);
    const listedSum = priced.reduce((s, r) => s + (r.dedupedCostUsd as number), 0);
    const unlisted = Math.max(0, total - listedSum);
    const unknownCount =
      cost.unknownCostRoots ?? all.filter((r) => !isNum(r.dedupedCostUsd)).length;
    return {
      all,
      total,
      major,
      minorCount: minor.length,
      minorSum,
      unlisted: unlisted >= 0.005 ? unlisted : 0,
      unlistedCount: Math.max(0, cost.rootsCount - all.length),
      unknownCount,
    };
  }, [cost]);

  const detectors = data?.frictionDetectors || [];
  const checkDetectors = useMemo(() => {
    const rank = (s: string) => (s === "alert" ? 0 : s === "warn" ? 1 : 2);
    return detectors
      .filter((d) => !CHARTED_DETECTORS.has(d.id))
      .map((d, idx) => ({ d, idx }))
      .sort((a, b) => rank(a.d.status) - rank(b.d.status) || a.idx - b.idx)
      .map((x) => x.d);
  }, [detectors]);

  const checkLabel = useCallback(
    (det: ObservabilityFrictionDetector): { word: string; figure: string } => {
      switch (det.id) {
        case "context_switch_intensity":
          return {
            word: "Switches",
            figure: att?.available ? `${att.switchesPerAttendedHour}/hr` : UNKNOWN,
          };
        case "voice_telemetry_integrity":
          return {
            word: "Voice",
            figure: att?.available ? fmtNum(att.voice.nullDurationCount) : UNKNOWN,
          };
        case "open_board_findings":
          return {
            word: "Findings",
            figure: cost?.available ? fmtNum(cost.openFindingsTotal) : UNKNOWN,
          };
        case "daily_capture_tcc_gaps":
          return {
            word: "Capture",
            figure: cap?.available ? fmtNum(cap.permissionGaps.length) : UNKNOWN,
          };
        case "shell_failure_rate":
          return { word: "Shell", figure: att?.available ? fmtPct(att.shell.failureRatePct) : UNKNOWN };
        default:
          return { word: det.title.split(" ")[0] || det.id, figure: det.metric };
      }
    },
    [att, cap, cost]
  );

  const generatedMs = data ? new Date(data.generatedAtUtc).getTime() : NaN;
  const snapshotAgeMs = Number.isNaN(generatedMs) ? 0 : nowMs - generatedMs;
  const isStale = Boolean(data) && snapshotAgeMs > STALE_AFTER_MS;
  const snapshotClock = data ? clockTime(data.generatedAtUtc) : UNKNOWN;
  const windowMismatch = Boolean(data) && !loading && data!.windowDays !== days;

  const cols = dayKeys.length;
  const hasEarlier = coverage.earlier.blocks > 0;
  const colPitch = chartWidth > 0 && cols > 0 ? (chartWidth - (hasEarlier ? 62 : 0)) / cols : 0;
  // A day label such as 12-07 needs about 44px.
  const labelStep =
    colPitch > 0 ? Math.max(1, Math.ceil(44 / colPitch)) : cols <= 16 ? 1 : cols <= 32 ? 3 : 7;
  const colStyle = {
    "--act-cols": cols,
    "--act-col-gap": cols <= 16 ? "1.8%" : cols <= 32 ? "0.6%" : "0.2%",
  } as React.CSSProperties;

  const focusPct =
    att && att.available && att.rawFocusHours > 0
      ? Math.round((att.attendedFocusHours / att.rawFocusHours) * 100)
      : null;
  const covPct = wd?.totals.summaryCoveragePct ?? null;
  const encPct = wd?.totals.encryptedRetentionPct ?? null;

  const renderDayLabel = (day: string, idx: number, hasData: boolean) =>
    (cols - 1 - idx) % labelStep === 0 ? (
      <span className={`act-day mono ${hasData ? "" : "is-empty"}`}>{day.slice(5)}</span>
    ) : (
      <span className="act-day" aria-hidden="true" />
    );

  const controls = (
    <div className="act-controls">
      {error && data && (
        <Tip
          title="Refresh failed"
          detail={`${error}. Showing the ${data.windowDays} day snapshot from ${snapshotClock}.`}
        >
          <span className="act-flag" role="status" tabIndex={0}>
            <span className="tf-dot is-crimson" aria-hidden="true" />
            Refresh failed
          </span>
        </Tip>
      )}
      {!error && isStale && (
        <Tip title={`Snapshot from ${snapshotClock}`} detail="Refresh to scan the local stores again.">
          <span className="act-flag mono" role="status" tabIndex={0}>
            <span className="tf-dot is-brass" aria-hidden="true" />
            {snapshotClock}
          </span>
        </Tip>
      )}
      <div className="tf-seg" role="group" aria-label="Time window">
        {WINDOWS.map((w) => (
          <button key={w} type="button" aria-pressed={days === w} onClick={() => setDays(w)}>
            {w}d
          </button>
        ))}
      </div>
      <Tip
        title={cameraSafe ? "Camera Safe is on" : "Camera Safe is off"}
        detail="Masks local file paths and run names on screen. The data stays as it is."
      >
        <button
          type="button"
          className="tf-iconbtn"
          onClick={() => setCameraSafe((v) => !v)}
          aria-pressed={cameraSafe}
          aria-label="Camera Safe"
        >
          {cameraSafe ? <EyeOff size={15} strokeWidth={1.7} /> : <Eye size={15} strokeWidth={1.7} />}
        </button>
      </Tip>
      <Tip
        title="Refresh"
        detail={
          data
            ? `Snapshot from ${snapshotClock}, ${data.cached ? "served from cache" : "scanned live"}${
                typeof data.queryMs === "number" ? ` in ${data.queryMs.toFixed(1)} ms` : ""
              }.`
            : "Scans local telemetry, Codex sessions, and the warehouse."
        }
      >
        <button
          type="button"
          className="tf-iconbtn"
          onClick={() => void load(days, true)}
          disabled={loading}
          aria-label="Refresh activity"
        >
          <RefreshCw size={15} strokeWidth={1.7} className={loading ? "act-spin" : ""} />
        </button>
      </Tip>
    </div>
  );

  // ----- Evidence drawer sections -------------------------------------------------------

  // An alert stays in the list unless the table or the drift lines already show the same facts.
  const otherAlerts = (wd?.alerts || []).filter((a) => {
    if (a.code === DRIFT_ALERT_CODE) return !wd?.modelsCache.exists;
    if (a.code === ROW_ALERT_CODE) {
      return !wd?.byModelAndCli.some((r) => r.model === a.model && r.cliVersion === a.cliVersion);
    }
    return true;
  });
  const ledgerLeadsDrawer = evidence?.subject === "spend" && !evidence.rootId;
  // The configured values print apart from their key names, each in its own element.
  const configSummaryShown = wd?.config.reasoningSummary || NOT_SET;
  const configModelShown = wd?.config.model || NOT_SET;
  const configEffortShown = wd?.config.reasoningEffort || NOT_SET;

  const sectionModels = () =>
    wd && (
      <section className="tf-drawer-section" key="models" aria-label="Model by CLI">
        <h3>Model by CLI</h3>
        {wd.byModelAndCli.length === 0 ? (
          <p className="act-ev-text">No Codex reasoning blocks in the last {wd.windowDays} days.</p>
        ) : (
          <table className="tf-table">
            <thead>
              <tr>
                <th>Model and CLI</th>
                <th className="r">Sessions</th>
                <th className="r">Summaries</th>
                <th className="r">Share</th>
                <th className="r">Encrypted</th>
              </tr>
            </thead>
            <tbody>
              {wd.byModelAndCli.map((row) => {
                const rowAlert = wd.alerts.find(
                  (a) => a.code === ROW_ALERT_CODE && a.model === row.model && a.cliVersion === row.cliVersion
                );
                const hasBlocks = row.reasoningBlocks > 0;
                return (
                  <tr key={`${row.model}-${row.cliVersion}`}>
                    <td>
                      <span className="mono act-ev-id">
                        {rowAlert && (
                          <span
                            className={`tf-dot act-ev-rowdot ${
                              rowAlert.severity === "warning" ? "is-crimson" : "is-brass"
                            }`}
                            role="img"
                            aria-label="Alert"
                            title={rowAlert.detail}
                          />
                        )}
                        {row.model}
                      </span>
                      <span className="mono act-ev-id act-ev-dim">CLI {row.cliVersion}</span>
                    </td>
                    <td className="r num">{fmtNum(row.sessions)}</td>
                    <td className="r num">
                      {fmtNum(row.withSummary)} / {fmtNum(row.reasoningBlocks)}
                    </td>
                    <td className="r num">{hasBlocks ? fmtPct(row.summaryCoveragePct) : ""}</td>
                    <td className="r num">{hasBlocks ? fmtPct(row.encryptedCoveragePct) : ""}</td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        )}
        {isNum(wd.modelCliRowsTotal) && wd.modelCliRowsTotal > wd.byModelAndCli.length && (
          <p className="act-ev-text">
            Showing {wd.byModelAndCli.length} of {wd.modelCliRowsTotal} model and CLI pairs, largest first.
          </p>
        )}
      </section>
    );

  const sectionDrift = () =>
    wd && (
      <section className="tf-drawer-section" key="drift" aria-label="Configuration drift">
        <h3>Configuration drift</h3>
        <dl className="tf-kv">
          <dt className="mono">config.toml</dt>
          <dd>
            {wd.config.exists ? (
              <>
                <span className="act-ev-pair">
                  <span className="code-mono act-ev-code act-ev-key">model_reasoning_summary</span>
                  <span className="code-mono act-ev-code act-ev-val">{configSummaryShown}</span>
                </span>
                <span className="act-ev-dim">
                  model {configModelShown}, effort {configEffortShown}
                </span>
              </>
            ) : (
              "File not found"
            )}
          </dd>
          <dt className="mono">models_cache.json</dt>
          <dd>
            {wd.modelsCache.exists ? (() => {
              const driftItems = wd.modelsCache.modelsSummaryDrift || [];
              const driftTotal = wd.modelsCache.modelsSummaryDriftTotal ?? driftItems.length;
              const describeDrift = (m: (typeof driftItems)[number]) => {
                const tags: string[] = [];
                if (m.defaultReasoningSummary === "none") tags.push("default=none");
                else if (m.defaultReasoningSummary == null) tags.push("default=unset");
                if (m.supportsReasoningSummaries === false) tags.push("unsupported");
                else if (m.supportsReasoningSummaries == null) tags.push("support=unknown");
                return tags.length > 0 ? `${m.model} (${tags.join(", ")})` : m.model;
              };
              return (
                <>
                  <span>
                    <span className="num">{driftTotal}</span>{" "}
                    {driftTotal === 1 ? "model has" : "models have"} reasoning summaries off, unsupported, or unspecified in the local catalog
                    {driftTotal > driftItems.length ? ` (showing ${driftItems.length} of ${driftTotal})` : ""}
                  </span>
                  {driftItems.length > 0 && (
                    <span className="mono act-ev-id">
                      {driftItems.map(describeDrift).join(", ")}
                    </span>
                  )}
                  <span className="act-ev-dim">
                    written by CLI {wd.modelsCache.clientVersion || UNKNOWN}
                    {wd.modelsCache.fetchedAt ? `, fetched ${fmtTs(wd.modelsCache.fetchedAt).slice(0, 16)}` : ""}
                  </span>
                </>
              );
            })() : (
              "File not found"
            )}
          </dd>
        </dl>
        {otherAlerts.length > 0 && (
          <ul className="act-ev-list">
            {otherAlerts.map((a, idx) => (
              <li key={`${a.code}-${a.model}-${a.cliVersion}-${idx}`}>
                <span
                  className={`tf-dot ${a.severity === "warning" ? "is-crimson" : "is-brass"}`}
                  aria-hidden="true"
                />
                <span>{a.detail}</span>
              </li>
            ))}
          </ul>
        )}
      </section>
    );

  const sectionSpend = () =>
    cost &&
    ledger && (
      <section className="tf-drawer-section" key="spend" aria-label="Spend ledger">
        <h3>Spend ledger</h3>
        {!cost.available ? (
          <p className="act-ev-text">{cost.error ? `Run index unavailable: ${cost.error}` : "Run index unavailable."}</p>
        ) : (
          <>
            {!ledgerLeadsDrawer && (
              <p className="act-ev-text">
                {fmtUsd(cost.totalDedupedCostUsd)} across {fmtNum(cost.rootsCount)}{" "}
                {cost.rootsCount === 1 ? "run" : "runs"}, all time.
              </p>
            )}
            <table className="tf-table act-ledger">
              <thead>
                <tr>
                  <th>Run</th>
                  <th className="r">Launches</th>
                  <th className="r">Cost</th>
                </tr>
              </thead>
              <tbody>
                {ledger.all.map((r) => (
                  <tr
                    key={r.rootId}
                    className={evidence?.rootId === r.rootId ? "is-current" : ""}
                    data-root={r.rootId}
                  >
                    <td>
                      <button
                        type="button"
                        className="act-ledger-open"
                        onClick={() => onOpenTeamup(r.rootId)}
                        aria-label={`Open run ${maskLabel(r.label || r.rootId, cameraSafe, "run")}`}
                      >
                        {maskLabel(r.label || r.rootId, cameraSafe, "run")} ↗
                      </button>
                      <span className="act-ev-dim">{r.providers.join(", ") || "local"}</span>
                    </td>
                    <td className="r num">{fmtNum(r.launchCount)}</td>
                    <td className="r num">{fmtUsd(r.dedupedCostUsd)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
            {ledger.unlistedCount > 0 && (
              <p className="act-ev-text">
                {fmtNum(ledger.unlistedCount)} more {ledger.unlistedCount === 1 ? "run is" : "runs are"} not
                listed here: {fmtUsd(ledger.unlisted)}.
              </p>
            )}
            <button
              type="button"
              className="tf-link"
              onClick={() => onOpenTeamup(evidence?.rootId ?? null)}
            >
              {evidence?.rootId ? "Open selected teamup ↗" : "Open Teamups ↗"}
            </button>
          </>
        )}
      </section>
    );

  const sectionDetectors = () => (
    <section className="tf-drawer-section" key="detectors" aria-label="Detectors">
      <h3>Detectors</h3>
      <ul className="act-ev-detectors">
        {detectors.map((det) => (
          <li
            key={det.id}
            data-detector={det.id}
            className={evidence?.detectorId === det.id ? "is-current" : ""}
          >
            <div className="act-ev-det-head">
              <span className={`tf-dot ${statusTone(det.status)}`} aria-hidden="true" />
              <span className="act-ev-det-title">{det.title}</span>
              <span className="act-ev-det-metric num">{det.metric}</span>
            </div>
            <p className="act-ev-text">
              <span className="act-sr">Status: {statusWord(det.status)}. </span>
              {det.detail}
            </p>
          </li>
        ))}
      </ul>
    </section>
  );

  const sectionFocus = () =>
    att && (
      <section className="tf-drawer-section" key="focus" aria-label="Focus">
        <h3>Focus</h3>
        {!att.available ? (
          <p className="act-ev-text">
            No telemetry database at{" "}
            <span className="code-mono act-ev-code">{maskLabel(att.dbPath, cameraSafe, "db")}</span>.
          </p>
        ) : (
          <>
            <dl className="tf-kv">
              <dt>Attended</dt>
              <dd className="num">{fmtHours(att.attendedFocusHours)}</dd>
              <dt>On screen</dt>
              <dd className="num">{fmtHours(att.rawFocusHours)}</dd>
              <dt>Idle removed</dt>
              <dd className="num">{fmtHours(att.idleOverlapHours)}</dd>
              <dt>App switches</dt>
              <dd className="num">
                {fmtNum(att.contextSwitches)} ({att.switchesPerAttendedHour}/hr)
              </dd>
              {att.attentionHygiene && (
                <>
                  <dt>In blocks of 15 min or more</dt>
                  <dd className="num">
                    {fmtPct(att.attentionHygiene.deepWorkSharePct)} ({fmtNum(att.attentionHygiene.blocks15mPlus)}{" "}
                    of {fmtNum(att.attentionHygiene.totalFocusBlocks)} blocks)
                  </dd>
                  <dt>Longest block</dt>
                  <dd className="num">{Math.round(att.attentionHygiene.longestFocusBlockMin)} min</dd>
                  <dt>Median block</dt>
                  <dd className="num">{att.attentionHygiene.medianFocusBlockMin.toFixed(1)} min</dd>
                </>
              )}
              <dt>Recorded</dt>
              <dd className="num">
                {att.earliestTsUtc ? fmtTs(att.earliestTsUtc).slice(0, 16) : UNKNOWN} to{" "}
                {att.latestTsUtc ? fmtTs(att.latestTsUtc).slice(0, 16) : UNKNOWN} UTC
              </dd>
            </dl>
            {att.topApps.length > 0 && (
              <table className="tf-table">
                <thead>
                  <tr>
                    <th>App</th>
                    <th className="r">Attended</th>
                    <th className="r">Share</th>
                  </tr>
                </thead>
                <tbody>
                  {att.topApps.map((app) => (
                    <tr key={app.app}>
                      <td>{app.app}</td>
                      <td className="r num">{fmtMinutes(app.attendedMinutes)}</td>
                      <td className="r num">{app.sharePct.toFixed(1)}%</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            )}
          </>
        )}
      </section>
    );

  const sectionWait = () =>
    lag && (
      <section className="tf-drawer-section" key="wait" aria-label="Waiting">
        <h3>Waiting</h3>
        <table className="tf-table">
          <thead>
            <tr>
              <th />
              <th className="r">p50</th>
              <th className="r">p90</th>
              <th className="r">Count</th>
              <th className="r">Total</th>
            </tr>
          </thead>
          <tbody>
            <tr>
              <td>You wait</td>
              <td className="r num">{fmtSecs(lag.p50AgentWaitSecs)}</td>
              <td className="r num">{fmtSecs(lag.p90AgentWaitSecs)}</td>
              <td className="r num">{fmtNum(lag.completedWaitsCount)}</td>
              <td className="r num">{fmtMinutes(lag.dedupedAgentWaitMinutes)}</td>
            </tr>
            <tr>
              <td>Agent waits</td>
              <td className="r num">{fmtSecs(lag.p50ReturnLagSecs)}</td>
              <td className="r num">{fmtSecs(lag.p90ReturnLagSecs)}</td>
              <td className="r num">{fmtNum(lag.returnLagsCount)}</td>
              <td className="r num">{fmtMinutes(lag.dedupedReturnLagMinutes)}</td>
            </tr>
          </tbody>
        </table>
        <p className="act-ev-text">
          Last {lag.windowDays} days, {fmtNum(lag.humanTurnsObserved)} of your prompts,{" "}
          {fmtNum(lag.machineSessionsExcluded)} agent-launched sessions left out. Overlapping waits count once.
          {lag.agentWaitBoundsSecs && lag.returnLagBoundsSecs && (
            <>
              {" "}
              A wait counts when the agent finished {fmtSecs(lag.agentWaitBoundsSecs[0])} to{" "}
              {fmtSecs(lag.agentWaitBoundsSecs[1])} after your prompt. An agent wait counts when your next
              prompt came {fmtSecs(lag.returnLagBoundsSecs[0])} to {fmtSecs(lag.returnLagBoundsSecs[1])} after
              it finished.
            </>
          )}
        </p>
      </section>
    );

  const sectionCapture = () =>
    cap &&
    att && (
      <section className="tf-drawer-section" key="capture" aria-label="Capture and devices">
        <h3>Capture and devices</h3>
        <dl className="tf-kv">
          <dt>Latest sealed snapshot</dt>
          <dd>
            {cap.available ? (
              <>
                <span className="code-mono act-ev-code">
                  {maskLabel(cap.snapshot || "", cameraSafe, "snapshot")}
                </span>
                <span className="act-ev-dim num">
                  {isNum(cap.filesCount) ? `${fmtNum(cap.filesCount)} files` : UNKNOWN},{" "}
                  {fmtBytes(cap.totalBytes)}, {fmtNum(cap.errors)} errors
                  {cap.capturedAtUtc ? `, ${fmtTs(cap.capturedAtUtc).slice(0, 16)} UTC` : ""}
                </span>
              </>
            ) : (
              "No sealed snapshot found"
            )}
          </dd>
          <dt>Permission gaps</dt>
          <dd>
            {!cap.available ? (
              UNKNOWN
            ) : cap.permissionGaps.length === 0 ? (
              <span className="num">0</span>
            ) : (
              cap.permissionGaps.map((g, i) => (
                <span key={`${g.key || "gap"}-${i}`} className="code-mono act-ev-code">
                  {g.key || g.source || "unknown source"}
                  {g.originPath ? ` (${maskLabel(g.originPath, cameraSafe, "tcc")})` : ""}
                </span>
              ))
            )}
          </dd>
          <dt>Voice dictation</dt>
          <dd className="num">
            {att.available ? (
              <>
                {fmtNum(att.voice.totalEvents)} events, {fmtPct(att.voice.okRatePct)} ok,{" "}
                {fmtNum(att.voice.nullDurationCount)} with no duration
                <span className="act-ev-dim">
                  {isNum(att.voice.totalAudioMinutes) ? `${att.voice.totalAudioMinutes} audio min` : UNKNOWN}, p50
                  inference {isNum(att.voice.p50InferenceSecs) ? `${att.voice.p50InferenceSecs}s` : UNKNOWN}
                </span>
              </>
            ) : (
              UNKNOWN
            )}
          </dd>
          <dt>Shell commands</dt>
          <dd className="num">
            {att.available ? (
              <>
                {fmtNum(att.shell.totalEvents)} run, {fmtPct(att.shell.failureRatePct)} exited non-zero
                <span className="act-ev-dim">
                  p50 {fmtMs(att.shell.p50DurationMs)}, p90 {fmtMs(att.shell.p90DurationMs)}
                  {att.shell.topBranches.length > 0
                    ? `, mostly on ${att.shell.topBranches.map((b) => b.branch).slice(0, 2).join(" and ")}`
                    : ""}
                </span>
              </>
            ) : (
              UNKNOWN
            )}
          </dd>
        </dl>
      </section>
    );

  const sectionWarehouse = () =>
    data && (
      <section className="tf-drawer-section" key="warehouse" aria-label="Warehouse models">
        <h3>Warehouse models</h3>
        {!data.warehouseActivity.available ? (
          <p className="act-ev-text">
            {data.warehouseActivity.error
              ? `Warehouse unavailable: ${data.warehouseActivity.error}`
              : "Warehouse unavailable."}
          </p>
        ) : data.warehouseActivity.topModels.length === 0 ? (
          <p className="act-ev-text">No model events in the last {data.windowDays} days.</p>
        ) : (
          <table className="tf-table">
            <thead>
              <tr>
                <th>Model, last {data.windowDays} days</th>
                <th className="r">Events</th>
                <th className="r">Reasoning</th>
              </tr>
            </thead>
            <tbody>
              {data.warehouseActivity.topModels.map((m) => (
                <tr key={m.model}>
                  <td className="mono act-ev-id">{m.model}</td>
                  <td className="r num">{fmtNum(m.events)}</td>
                  <td className="r num">{fmtNum(m.thinkingEvents)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
        {att && (
          <p className="act-ev-text">
            Read from <span className="code-mono act-ev-code">{maskLabel(att.dbPath, cameraSafe, "db")}</span>,{" "}
            <span className="code-mono act-ev-code">~/.codex/sessions</span>, and{" "}
            <span className="code-mono act-ev-code">corpus.duckdb</span>. Nothing is written.
          </p>
        )}
      </section>
    );

  const sectionBuilders: Record<string, () => React.ReactNode> = {
    models: sectionModels,
    drift: sectionDrift,
    spend: sectionSpend,
    detectors: sectionDetectors,
    focus: sectionFocus,
    wait: sectionWait,
    capture: sectionCapture,
    warehouse: sectionWarehouse,
  };

  const subjectSummary = (): { title: string; figure: string; text: string } | null => {
    if (!evidence || !data || !att || !lag || !wd || !cost) return null;
    const det = evidence.detectorId ? detectors.find((d) => d.id === evidence.detectorId) : undefined;
    if (det) return { title: det.title, figure: det.metric, text: det.detail };
    switch (evidence.subject) {
      case "codex":
        return {
          title: "Codex summaries",
          figure: `${fmtNum(wd.totals.withSummary)} / ${fmtNum(wd.totals.reasoningBlocks)}`,
          text:
            wd.totals.reasoningBlocks === 0
              ? `No Codex reasoning blocks in the last ${wd.windowDays} days.`
              : `${fmtPct(covPct)} of reasoning blocks carried a summary in the last ${wd.windowDays} days. ${fmtPct(encPct)} kept their encrypted content.`,
        };
      case "spend": {
        const root = evidence.rootId ? ledger?.all.find((r) => r.rootId === evidence.rootId) : undefined;
        if (root) {
          return {
            title: maskLabel(root.label || root.rootId, cameraSafe, "run"),
            figure: fmtUsd(root.dedupedCostUsd),
            text: `${fmtNum(root.launchCount)} launches on ${root.providers.join(", ") || "local"}.`,
          };
        }
        return {
          title: "Teamup spend",
          figure: spendFigure,
          text: `${fmtNum(cost.rootsCount)} Teamup runs, all time. Other Claude and Codex sessions are not priced. The window above does not change it. Each message ID is billed once.`,
        };
      }
      case "focus":
        return {
          title: "Focus",
          figure: att.available ? fmtHours(att.attendedFocusHours) : UNKNOWN,
          text: !att.available
            ? "No telemetry database found."
            : focusPct == null
            ? `Last ${att.windowDays} days, with idle time removed.`
            : `${focusPct}% of ${fmtHours(att.rawFocusHours)} on screen in the last ${att.windowDays} days, with idle time removed.`,
        };
      case "wait":
        return {
          title: "Agents waiting",
          figure: `${lag.returnLagMinutesPerDay.toFixed(1)} min/day`,
          text: `Time finished agents sat before your next prompt, averaged over the last ${lag.windowDays} days.`,
        };
      default: {
        const open = detectors.filter((d) => d.status !== "ok").length;
        return {
          title: "Checks",
          figure: `${open} / ${detectors.length}`,
          text: `${open} of ${detectors.length} detectors ${open === 1 ? "needs" : "need"} a look.`,
        };
      }
    }
  };

  const summary = subjectSummary();

  // ----- Render -------------------------------------------------------------------------

  return (
    <div className="act-view">
      <div className="act-main">
        {!data || !att || !lag || !wd || !cap || !cost || !ledger ? (
          <div className="act-grid is-blank">
            <div className="act-headcell" />
            <div className="act-chart tf-stage">
              {controls}
              {error ? (
                <div className="tf-note is-error" role="alert">
                  Analytics could not load: {error}
                  <div>
                    <button type="button" className="tf-btn act-retry" onClick={() => void load(days, true)}>
                      Try again
                    </button>
                  </div>
                </div>
              ) : warehouseEmpty ? (
                <WarehouseSetupPanel
                  subject="Analytics"
                  onRefresh={() => {
                    void onRefreshMeta?.();
                    void load(days, true);
                  }}
                  refreshing={loading}
                />
              ) : (
                <div className="tf-note" role="status">
                  Reading local telemetry
                </div>
              )}
            </div>
          </div>
        ) : (
          <div className={`act-grid ${loading ? "is-loading" : ""}`} aria-busy={loading}>
            {/* Focus */}
            <button
              type="button"
              className="act-headcell act-head"
              onClick={() => openEvidence({ subject: "focus" })}
              aria-label={`Focus ${att.available ? fmtHours(att.attendedFocusHours) : UNKNOWN}. Open evidence.`}
            >
              <span className="act-lbl">
                <span>Focus</span>
                <span className="act-inspect-cue">Evidence ↗</span>
              </span>
              <span className="act-fig-hero">{att.available ? fmtHours(att.attendedFocusHours) : UNKNOWN}</span>
              {att.available && focusPct != null && (
                <>
                  <span className="act-subbar" aria-hidden="true">
                    <i style={{ width: `${Math.min(100, focusPct)}%` }} />
                  </span>
                  <span className="act-sub mono">
                    {focusPct}% of {fmtHours(att.rawFocusHours)}
                  </span>
                </>
              )}
            </button>
            <div className="act-chart act-chart-first tf-stage" ref={setChartEl}>
              {controls}
              <div className="act-live-readout mono" aria-live="polite">
                {(() => {
                  const hRow = hoveredFocusDay ? focusByDay.get(hoveredFocusDay) : null;
                  if (hoveredFocusDay && hRow) {
                    return `${hoveredFocusDay} · ${hRow.attendedHours.toFixed(2)}h attended · ${fmtNum(hRow.switches)} switches · Click bar to open Logs ↗`;
                  }
                  if (windowMismatch) return `Showing the last ${windowDays} days · Click any day bar to inspect Logs`;
                  return "Hover a day bar for exact hours · Click any bar to filter Logs";
                })()}
              </div>
              {!att.available ? (
                <div className="act-empty">No telemetry database found</div>
              ) : att.dailyFocus.length === 0 ? (
                <div className="act-empty">No focus recorded in the last {att.windowDays} days</div>
              ) : (
                <div
                  className={`act-cols ${hasEarlier ? "has-earlier" : ""}`}
                  style={colStyle}
                  role="group"
                  aria-label="Attended focus by day"
                >
                  {hasEarlier && <div className="act-col" aria-hidden="true" />}
                  {dayKeys.map((day, idx) => {
                    const row = focusByDay.get(day);
                    const pct = row && maxFocusHours > 0 ? Math.max(4, (row.attendedHours / maxFocusHours) * 100) : 0;
                    const active = hoveredFocusDay === day;
                    return (
                      <button
                        type="button"
                        className={`act-col act-col-btn ${row ? "has-data" : "is-blank-day"} ${active ? "is-hovered" : ""}`}
                        key={day}
                        disabled={!row}
                        onMouseEnter={() => row && setHoveredFocusDay(day)}
                        onMouseLeave={() => setHoveredFocusDay((cur) => (cur === day ? null : cur))}
                        onFocus={() => row && setHoveredFocusDay(day)}
                        onBlur={() => setHoveredFocusDay((cur) => (cur === day ? null : cur))}
                        onClick={() => {
                          if (!row) return;
                          if (onOpenLogsForDay) onOpenLogsForDay(day);
                          else openEvidence({ subject: "focus" });
                        }}
                        title={
                          row
                            ? `${day}: ${row.attendedHours.toFixed(2)}h attended, ${fmtNum(row.switches)} app switches. Click to inspect Logs for ${day}.`
                            : `${day}: no focus recorded`
                        }
                        aria-label={
                          row
                            ? `${day}: ${row.attendedHours.toFixed(2)} hours attended. Open Logs for ${day}.`
                            : `${day}: no focus recorded`
                        }
                      >
                        <span className="act-plot">
                          {row && <span className="act-focus-bar" style={{ height: `${pct}%` }} />}
                        </span>
                        {renderDayLabel(day, idx, Boolean(row))}
                      </button>
                    );
                  })}
                </div>
              )}
            </div>

            {/* Codex summaries */}
            <button
              type="button"
              className="act-headcell act-head"
              onClick={() => openEvidence({ subject: "codex" })}
              aria-label={`Codex summaries ${fmtNum(wd.totals.withSummary)} of ${fmtNum(
                wd.totals.reasoningBlocks
              )}, ${statusWord(wd.status)}. Open evidence.`}
            >
              <span className="act-lbl">
                <span className={`tf-dot ${statusTone(wd.status)}`} aria-hidden="true" />
                <span>Codex summaries</span>
                <span className="act-inspect-cue">Evidence ↗</span>
              </span>
              <span className="act-fig">
                {fmtNum(wd.totals.withSummary)} / {fmtNum(wd.totals.reasoningBlocks)}
              </span>
              <span className="act-sub mono">
                {wd.totals.reasoningBlocks === 0
                  ? "no blocks"
                  : `${fmtPct(covPct)} · ${fmtPct(encPct)} encrypted`}
              </span>
            </button>
            <div className="act-chart tf-stage">
              {wd.totals.reasoningBlocks === 0 ? (
                <div className="act-empty">No Codex reasoning records found in the last {wd.windowDays} days</div>
              ) : (
                <div className="act-cov">
                  <div className="act-cov-toprow">
                    <button
                      type="button"
                      className="act-cov-bars-btn"
                      onClick={() => openEvidence({ subject: "codex" })}
                      title={`${fmtPct(covPct)} summarized (${fmtNum(wd.totals.withSummary)}/${fmtNum(wd.totals.reasoningBlocks)}), ${fmtPct(encPct)} encrypted kept. Click for model-by-CLI breakdown.`}
                    >
                      <span className="act-cov-total">
                        <i style={{ width: `${Math.min(100, covPct ?? 0)}%` }} />
                      </span>
                      <span className="act-cov-enc">
                        <i style={{ width: `${Math.min(100, encPct ?? 0)}%` }} />
                      </span>
                    </button>
                    <span className="act-cov-readout mono" aria-live="polite">
                      {(() => {
                        if (hoveredCovDay === "__earlier__") {
                          const p = coverage.earlier.blocks > 0 ? ((coverage.earlier.withSummary / coverage.earlier.blocks) * 100).toFixed(1) : "0";
                          return `Before ${dayKeys[0]} · ${fmtNum(coverage.earlier.withSummary)} / ${fmtNum(coverage.earlier.blocks)} (${p}%) · Click for evidence`;
                        }
                        const r = hoveredCovDay ? coverage.byDay.get(hoveredCovDay) : null;
                        if (hoveredCovDay && r) {
                          const p = ((r.withSummary / r.blocks) * 100).toFixed(1);
                          return `${hoveredCovDay} · ${fmtNum(r.withSummary)} / ${fmtNum(r.blocks)} summaries (${p}%) · Click to filter Codex Logs ↗`;
                        }
                        return `${fmtPct(covPct)} summarized · ${fmtPct(encPct)} encrypted kept · Click a day to filter Codex Logs`;
                      })()}
                    </span>
                  </div>

                  <div className={`act-cols ${hasEarlier ? "has-earlier" : ""}`} style={colStyle}>
                    {hasEarlier && (
                      <button
                        type="button"
                        className={`act-col act-col-btn has-data ${hoveredCovDay === "__earlier__" ? "is-hovered" : ""}`}
                        onMouseEnter={() => setHoveredCovDay("__earlier__")}
                        onMouseLeave={() => setHoveredCovDay((cur) => (cur === "__earlier__" ? null : cur))}
                        onFocus={() => setHoveredCovDay("__earlier__")}
                        onBlur={() => setHoveredCovDay((cur) => (cur === "__earlier__" ? null : cur))}
                        onClick={() => openEvidence({ subject: "codex" })}
                        title={`Before ${dayKeys[0]}: ${fmtNum(coverage.earlier.withSummary)} of ${fmtNum(coverage.earlier.blocks)} blocks`}
                      >
                        <span className="act-plot">
                          <span
                            className="act-cov-box is-earlier"
                            style={{
                              height: `${Math.max(10, Math.sqrt(coverage.earlier.blocks / coverage.maxBlocks) * 100)}%`,
                            }}
                          >
                            <i
                              style={{
                                height: `${(coverage.earlier.withSummary / coverage.earlier.blocks) * 100}%`,
                              }}
                            />
                          </span>
                        </span>
                        <span className="act-day mono">earlier</span>
                      </button>
                    )}
                    {dayKeys.map((day, idx) => {
                      const row = coverage.byDay.get(day);
                      const hasBlocks = Boolean(row && row.blocks > 0);
                      const active = hoveredCovDay === day;
                      return (
                        <button
                          type="button"
                          className={`act-col act-col-btn ${hasBlocks ? "has-data" : "is-blank-day"} ${active ? "is-hovered" : ""}`}
                          key={day}
                          disabled={!hasBlocks}
                          onMouseEnter={() => hasBlocks && setHoveredCovDay(day)}
                          onMouseLeave={() => setHoveredCovDay((cur) => (cur === day ? null : cur))}
                          onFocus={() => hasBlocks && setHoveredCovDay(day)}
                          onBlur={() => setHoveredCovDay((cur) => (cur === day ? null : cur))}
                          onClick={() => {
                            if (!hasBlocks) return;
                            if (onOpenLogsForDay) onOpenLogsForDay(day, "codex");
                            else openEvidence({ subject: "codex" });
                          }}
                          title={
                            row && row.blocks > 0
                              ? `${day}: ${fmtNum(row.withSummary)} / ${fmtNum(row.blocks)} blocks summarized (${((row.withSummary / row.blocks) * 100).toFixed(1)}%). Click to inspect Codex Logs for ${day}.`
                              : `${day}: no Codex reasoning blocks`
                          }
                        >
                          <span className="act-plot">
                            {row && row.blocks > 0 && (
                              <span
                                className="act-cov-box"
                                style={{
                                  height: `${Math.max(10, Math.sqrt(row.blocks / coverage.maxBlocks) * 100)}%`,
                                }}
                              >
                                <i
                                  style={{
                                    height: `${(row.withSummary / row.blocks) * 100}%`,
                                    minHeight: row.withSummary > 0 ? 2 : 0,
                                  }}
                                />
                              </span>
                            )}
                          </span>
                          {renderDayLabel(day, idx, hasBlocks)}
                        </button>
                      );
                    })}
                  </div>
                </div>
              )}
            </div>

            {/* Agents waiting */}
            <button
              type="button"
              className="act-headcell act-head"
              onClick={() => openEvidence({ subject: "wait" })}
              aria-label={`Agents waiting ${lag.returnLagMinutesPerDay.toFixed(1)} minutes per day. Open evidence.`}
            >
              <span className="act-lbl">
                <span>Agents waiting</span>
                <span className="act-inspect-cue">Evidence ↗</span>
              </span>
              <span className="act-fig">{lag.returnLagMinutesPerDay.toFixed(1)} min/day</span>
            </button>
            <div className="act-chart act-wait tf-stage">
              {(
                [
                  ["You wait", lag.p50AgentWaitSecs, lag.p90AgentWaitSecs, lag.completedWaitsCount, "from your prompt to the agent finishing"],
                  ["Agent waits", lag.p50ReturnLagSecs, lag.p90ReturnLagSecs, lag.returnLagsCount, "from the agent finishing to your next prompt"],
                ] as const
              ).map(([label, p50, p90, count, meaning]) => (
                <button
                  key={label}
                  type="button"
                  className={`act-wait-row ${hoveredWaitLabel === label ? "is-hovered" : ""}`}
                  onMouseEnter={() => setHoveredWaitLabel(label)}
                  onMouseLeave={() => setHoveredWaitLabel((cur) => (cur === label ? null : cur))}
                  onClick={() => openEvidence({ subject: "wait" })}
                  title={`${label}: p50 ${fmtSecs(p50)}, p90 ${fmtSecs(p90)} (${fmtNum(count)} measured ${meaning})`}
                  aria-label={`${label}: p50 ${fmtSecs(p50)}, p90 ${fmtSecs(p90)}. Open evidence.`}
                >
                  <span className="act-wait-lbl">{label}</span>
                  <span className="act-wait-track">
                    {isNum(p50) && isNum(p90) ? (
                      <>
                        <span
                          className="act-wait-span"
                          style={{
                            left: `${logPos(p50)}%`,
                            width: `${Math.max(0, logPos(p90) - logPos(p50))}%`,
                          }}
                        />
                        <span className="act-wait-dot" style={{ left: `${logPos(p50)}%` }} />
                        <span className="act-wait-dot is-p90" style={{ left: `${logPos(p90)}%` }} />
                      </>
                    ) : (
                      <span className="act-wait-unknown mono">{UNKNOWN}</span>
                    )}
                  </span>
                  <span className="act-wait-val mono">
                    p50 {fmtSecs(p50)} · p90 {fmtSecs(p90)}
                  </span>
                </button>
              ))}
              <div className="act-wait-axis mono" aria-hidden="true">
                {AXIS_TICKS.map(([secs, label], idx) => (
                  <span
                    key={label}
                    className={idx === 0 ? "is-first" : idx === AXIS_TICKS.length - 1 ? "is-last" : ""}
                    style={{ left: `${logPos(secs)}%` }}
                  >
                    {label}
                  </span>
                ))}
              </div>
            </div>

            {/* Spend */}
            <button
              type="button"
              className="act-headcell act-head"
              onClick={() => openEvidence({ subject: "spend" })}
              aria-label={`Teamup spend ${spendFigure} across ${fmtNum(
                cost.rootsCount
              )} runs, all time. Open evidence.`}
            >
              <span className="act-lbl">
                <span>Teamup spend</span>
                <span className="act-inspect-cue">Ledger ↗</span>
              </span>
              <span className="act-fig">{spendFigure}</span>
              <span className="act-sub mono">
                {cost.available
                  ? `${fmtNum(cost.rootsCount)} ${cost.rootsCount === 1 ? "run" : "runs"} · all time`
                  : "run index unavailable"}
              </span>
            </button>
            <div className="act-chart act-spend tf-stage">
              {!cost.available ? (
                <div className="act-empty">{cost.error ? `Run index unavailable: ${cost.error}` : "Run index unavailable"}</div>
              ) : ledger.total <= 0 ? (
                <div className="act-empty">No priced Teamup runs yet. Other Claude and Codex sessions are not priced.</div>
              ) : (
                <>
                  <div className="act-spend-bar" role="group" aria-label="Spend by run, widest first">
                    {ledger.major.map((r, idx) => {
                      const usd = r.dedupedCostUsd as number;
                      const share = usd / ledger.total;
                      const name = maskLabel(r.label || r.rootId, cameraSafe, "run");
                      return (
                        <button
                          key={r.rootId}
                          type="button"
                          className={`act-spend-seg num is-rank-${Math.min(idx, 2)} ${hoveredSpendId === r.rootId ? "is-hovered" : ""}`}
                          style={{ flexGrow: usd }}
                          onMouseEnter={() => setHoveredSpendId(r.rootId)}
                          onMouseLeave={() => setHoveredSpendId((cur) => (cur === r.rootId ? null : cur))}
                          onClick={() => openEvidence({ subject: "spend", rootId: r.rootId })}
                          title={`${name}: ${fmtUsd(usd)} (${(share * 100).toFixed(1)}%, ${fmtNum(r.launchCount)} launches)`}
                          aria-label={`${name}: ${fmtUsd(usd)}. Open evidence.`}
                        >
                          {idx < 3 && share * chartWidth >= 46 ? `$${Math.round(usd).toLocaleString("en-US")}` : ""}
                        </button>
                      );
                    })}
                    {ledger.minorSum > 0 && (
                      <button
                        type="button"
                        className="act-spend-seg is-rest"
                        style={{ flexGrow: ledger.minorSum }}
                        onMouseEnter={() => setHoveredSpendId("__minor__")}
                        onMouseLeave={() => setHoveredSpendId((cur) => (cur === "__minor__" ? null : cur))}
                        onClick={() => openEvidence({ subject: "spend" })}
                        title={`${fmtNum(ledger.minorCount)} smaller runs: ${fmtUsd(ledger.minorSum)}`}
                        aria-label={`${fmtNum(ledger.minorCount)} smaller runs: ${fmtUsd(ledger.minorSum)}. Open evidence.`}
                      />
                    )}
                    {ledger.unlisted > 0 && (
                      <button
                        type="button"
                        className="act-spend-seg is-rest tf-hatch"
                        style={{ flexGrow: ledger.unlisted }}
                        onMouseEnter={() => setHoveredSpendId("__unlisted__")}
                        onMouseLeave={() => setHoveredSpendId((cur) => (cur === "__unlisted__" ? null : cur))}
                        onClick={() => openEvidence({ subject: "spend" })}
                        title={`${fmtNum(ledger.unlistedCount)} runs not listed: ${fmtUsd(ledger.unlisted)}`}
                        aria-label={`Runs not listed: ${fmtUsd(ledger.unlisted)}. Open evidence.`}
                      />
                    )}
                  </div>
                  <div className="act-sub mono" aria-live="polite">
                    {(() => {
                      if (hoveredSpendId === "__minor__") {
                        return `${fmtNum(ledger.minorCount)} smaller runs · ${fmtUsd(ledger.minorSum)} · Click for full ledger ↗`;
                      }
                      if (hoveredSpendId === "__unlisted__") {
                        return `${fmtNum(ledger.unlistedCount)} unlisted runs · ${fmtUsd(ledger.unlisted)}`;
                      }
                      const r = hoveredSpendId ? ledger.major.find((x) => x.rootId === hoveredSpendId) : null;
                      if (r) {
                        const usd = r.dedupedCostUsd as number;
                        return `${maskLabel(r.label || r.rootId, cameraSafe, "run")} · ${fmtUsd(usd)} (${((usd / ledger.total) * 100).toFixed(1)}%) · Click to open run ↗`;
                      }
                      return ledger.unknownCount > 0
                        ? `${fmtNum(ledger.unknownCount)} ${ledger.unknownCount === 1 ? "run has" : "runs have"} no known cost · Hover or click any segment`
                        : "Hover or click any segment to inspect run spend";
                    })()}
                  </div>
                </>
              )}
            </div>

            {/* Checks */}
            <button
              type="button"
              className="act-headcell act-head"
              onClick={() => openEvidence({ subject: "checks" })}
              aria-label={`Checks: ${checkDetectors.filter((d) => d.status !== "ok").length} of ${
                checkDetectors.length
              } need a look. Open evidence.`}
            >
              <span className="act-lbl">
                <span>Checks</span>
                <span className="act-inspect-cue">Evidence ↗</span>
              </span>
            </button>
            <div className="act-chart act-checks tf-stage">
              {checkDetectors.length === 0 ? (
                <div className="act-empty">No detectors reported</div>
              ) : (
                checkDetectors.map((det) => {
                  const { word, figure } = checkLabel(det);
                  const clear = det.status === "ok";
                  return (
                    <Tip key={det.id} title={det.title} detail={det.metric}>
                      <button
                        type="button"
                        className="act-check mono"
                        onClick={() => openEvidence({ subject: "checks", detectorId: det.id })}
                        aria-label={`${det.title}: ${det.metric}, ${statusWord(det.status)}. Open evidence.`}
                      >
                        <span className={`tf-dot ${statusTone(det.status)}`} aria-hidden="true" />
                        {!clear && (
                          <span>
                            {word} {figure}
                          </span>
                        )}
                      </button>
                    </Tip>
                  );
                })
              )}
            </div>
          </div>
        )}
      </div>

      {evidence && data && summary && (
        <aside className="tf-drawer act-evidence" aria-label="Evidence" ref={drawerRef}>
          <div className="tf-drawer-head">
            <h2 className="tf-drawer-title">Evidence</h2>
            <button
              type="button"
              className="tf-iconbtn"
              onClick={closeEvidence}
              aria-label="Close evidence"
              ref={closeBtnRef}
            >
              <X size={16} strokeWidth={1.7} />
            </button>
          </div>
          <div className="act-ev-subject">
            <div className="act-ev-subject-title">{summary.title}</div>
            <div className="act-ev-subject-fig num">{summary.figure}</div>
            <p className="act-ev-text">{summary.text}</p>
          </div>
          {SECTION_ORDER[evidence.subject].map((id) => sectionBuilders[id]())}
        </aside>
      )}
    </div>
  );
};
