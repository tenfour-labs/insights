import React, { useEffect, useMemo, useRef, useState } from "react";
import { PROVIDER_FAMILIES, PROVIDER_ORDER } from "../brandAssets";
import type { EventKindCategoryId, EventsHistogramResponse, ProviderFamilyId } from "../types";
import { KIND_CATEGORIES, KindGlyph } from "./KindGlyph";

const ROW_H = 26;
const ROW_GAP = 4;
const BAR_MAX = 24;
const ROWS_H = PROVIDER_ORDER.length * ROW_H + (PROVIDER_ORDER.length - 1) * ROW_GAP;
const DAY_MS = 86_400_000;
const MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];

export function fmtCompactCount(n: number): string {
  if (n >= 1_000_000) return `${(n / 1_000_000).toFixed(2).replace(/\.?0+$/, "")}M`;
  if (n >= 100_000) return `${Math.round(n / 1_000)}K`;
  if (n >= 1_000) return `${(n / 1_000).toFixed(1).replace(/\.0$/, "")}K`;
  return String(n);
}

function shortDay(ms: number): string {
  const d = new Date(ms);
  return `${MONTHS[d.getUTCMonth()]} ${d.getUTCDate()}, ${d.getUTCFullYear()}`;
}

function isoDay(ms: number): string {
  return new Date(ms).toISOString().slice(0, 10);
}

function parseBound(raw: string, endOfDay: boolean): number | null {
  if (!raw) return null;
  const iso = raw.includes("T") ? raw : `${raw}T${endOfDay ? "23:59:59" : "00:00:00"}Z`;
  const ms = Date.parse(iso);
  return Number.isFinite(ms) ? ms : null;
}

export interface TimePresetDef {
  id: "24h" | "7d" | "30d" | "all";
  label: string;
  days: number | null;
}

export const TIME_PRESETS: readonly TimePresetDef[] = [
  { id: "24h", label: "24h", days: 1 },
  { id: "7d", label: "7d", days: 7 },
  { id: "30d", label: "30d", days: 30 },
  { id: "all", label: "All", days: null },
];

/** Computes an inclusive UTC YYYY-MM-DD start date at click time so date inputs stay valid and current. */
export function computePresetFrom(days: number | null, now = Date.now()): string {
  if (days == null) return "";
  return isoDay(now - days * DAY_MS);
}

interface HistogramProps {
  data: EventsHistogramResponse | null;
  error: string | null;
  onRetry?: () => void;
  noun: string;
  mutedFamilies: ReadonlySet<ProviderFamilyId>;
  onToggleFamily: (family: ProviderFamilyId, solo: boolean) => void;
  dateFrom: string;
  dateTo: string;
  presets: readonly TimePresetDef[];
  onRangeChange: (from: string, to: string) => void;
  playheadTs: string | null;
}

/**
 * All-time histogram on the black chart stage: one row and one colour per provider,
 * a hatched bin for events without a timestamp, year numerals, range presets, and a brush.
 * Bar height = max(2, 24 * sqrt(n / largest bucket)).
 */
export const LogsHistogram: React.FC<HistogramProps> = ({
  data,
  error,
  onRetry,
  noun,
  mutedFamilies,
  onToggleFamily,
  dateFrom,
  dateTo,
  presets,
  onRangeChange,
  playheadTs,
}) => {
  const plotRef = useRef<HTMLDivElement | null>(null);
  const [width, setWidth] = useState(0);
  const [drag, setDrag] = useState<{
    mode: "draw" | "move" | "resize-l" | "resize-r";
    a: number;
    b: number;
    anchorIdx: number;
    origLo: number;
    origHi: number;
  } | null>(null);
  const [hoverIdx, setHoverIdx] = useState<number | null>(null);

  useEffect(() => {
    const el = plotRef.current;
    if (!el) return;
    const ro = new ResizeObserver((entries) => {
      const w = entries[0]?.contentRect.width || 0;
      setWidth(Math.floor(w));
    });
    ro.observe(el);
    setWidth(Math.floor(el.getBoundingClientRect().width));
    return () => ro.disconnect();
  }, []);

  const starts = useMemo(
    () => (data?.bucketStarts || []).map((d) => Date.parse(`${d}T00:00:00Z`)),
    [data]
  );
  const n = starts.length;
  const step = n > 0 && width > 0 ? width / n : 0;
  const bucketMs = data?.bucket === "month" ? 30.44 * DAY_MS : 7 * DAY_MS;
  const axisEnd = n > 0 ? starts[n - 1] + bucketMs : 0;

  const xOf = (ms: number): number => {
    if (n === 0 || step === 0) return 0;
    if (ms <= starts[0]) return 0;
    if (ms >= axisEnd) return width;
    let lo = 0;
    let hi = n - 1;
    while (lo < hi) {
      const mid = (lo + hi + 1) >> 1;
      if (starts[mid] <= ms) lo = mid;
      else hi = mid - 1;
    }
    const end = lo + 1 < n ? starts[lo + 1] : axisEnd;
    const frac = end > starts[lo] ? (ms - starts[lo]) / (end - starts[lo]) : 0;
    return (lo + Math.min(1, Math.max(0, frac))) * step;
  };

  const bars = useMemo(() => {
    if (!data || n === 0 || step === 0) return null;
    const max = Math.max(1, data.maxBucketCount);
    const gap = step >= 5 ? 2 : step >= 2.5 ? 1 : 0;
    const bw = Math.max(1, step - gap);
    return PROVIDER_ORDER.map((family, row) => {
      const series = data.providers[family] || [];
      const base = row * (ROW_H + ROW_GAP) + ROW_H - 1;
      const info = PROVIDER_FAMILIES[family];
      const rects: React.ReactNode[] = [];
      for (let i = 0; i < n; i++) {
        const count = series[i] || 0;
        if (!count) continue;
        const h = Math.max(2, Math.round(BAR_MAX * Math.sqrt(count / max)));
        rects.push(
          <rect key={i} x={i * step} y={base - h} width={bw} height={h} rx={bw >= 3 ? 1 : 0}>
            <title>{`${info.name}, ${data.bucket} of ${data.bucketStarts[i]}: ${count.toLocaleString("en-US")} ${noun}`}</title>
          </rect>
        );
      }
      return (
        <g
          key={family}
          fill={info.colorVar}
          opacity={mutedFamilies.has(family) ? 0.18 : 1}
          data-family={family}
        >
          {rects}
        </g>
      );
    });
  }, [data, n, step, mutedFamilies, noun]);

  const yearMarks = useMemo(() => {
    const out: Array<{ year: number; pct: number }> = [];
    let prev = -1;
    for (let i = 0; i < n; i++) {
      const y = new Date(starts[i]).getUTCFullYear();
      if (y !== prev) {
        // The first bucket carries its year only when it opens the axis or starts a new year.
        out.push({ year: y, pct: (i / n) * 100 });
        prev = y;
      }
    }
    return out.filter((m, i, arr) => i === arr.length - 1 || arr[i + 1].pct - m.pct > 3.5);
  }, [starts, n]);

  const idxAt = (clientX: number): number => {
    const rect = plotRef.current?.getBoundingClientRect();
    if (!rect || n === 0 || rect.width === 0) return 0;
    const raw = Math.floor(((clientX - rect.left) / rect.width) * n);
    return Math.min(n - 1, Math.max(0, raw));
  };

  const commitRange = (a: number, b: number) => {
    const lo = Math.min(a, b);
    const hi = Math.max(a, b);
    const from = isoDay(starts[lo]);
    const endMs = (hi + 1 < n ? starts[hi + 1] : axisEnd) - DAY_MS;
    onRangeChange(from, isoDay(Math.max(endMs, starts[lo])));
  };

  const fromMs = parseBound(dateFrom, false);
  const toMs = parseBound(dateTo, true);
  const hasRange = fromMs != null || toMs != null;

  const bucketIdxForMs = (ms: number): number => {
    if (n === 0) return 0;
    if (ms <= starts[0]) return 0;
    if (ms >= axisEnd) return n - 1;
    let lo = 0;
    let hi = n - 1;
    while (lo < hi) {
      const mid = (lo + hi + 1) >> 1;
      if (starts[mid] <= ms) lo = mid;
      else hi = mid - 1;
    }
    return lo;
  };

  const currentLoIdx = fromMs != null ? bucketIdxForMs(fromMs) : 0;
  const currentHiIdx = toMs != null ? bucketIdxForMs(toMs) : Math.max(0, n - 1);

  const selX1 = drag ? Math.min(drag.a, drag.b) * step : fromMs != null ? xOf(fromMs) : 0;
  const selX2 = drag
    ? (Math.max(drag.a, drag.b) + 1) * step
    : toMs != null
    ? xOf(toMs)
    : width;
  const showSel = Boolean(drag) || hasRange;
  const selW = Math.max(8, selX2 - selX1);
  const selLeft = Math.min(selX1, Math.max(0, width - selW));

  const startBrushGesture = (
    e: React.PointerEvent<HTMLElement>,
    mode: "draw" | "move" | "resize-l" | "resize-r"
  ) => {
    if (n === 0 || e.button !== 0) return;
    e.stopPropagation();
    const i = idxAt(e.clientX);
    plotRef.current?.setPointerCapture(e.pointerId);
    if (mode === "draw") {
      setDrag({ mode, a: i, b: i, anchorIdx: i, origLo: i, origHi: i });
    } else {
      const lo = Math.min(currentLoIdx, currentHiIdx);
      const hi = Math.max(currentLoIdx, currentHiIdx);
      setDrag({ mode, a: lo, b: hi, anchorIdx: i, origLo: lo, origHi: hi });
    }
  };

  const applyDragPointer = (i: number) => {
    setDrag((d) => {
      if (!d) return d;
      if (d.mode === "draw") return { ...d, b: i };
      if (d.mode === "move") {
        const span = d.origHi - d.origLo;
        const delta = i - d.anchorIdx;
        const nextLo = Math.max(0, Math.min(Math.max(0, n - 1 - span), d.origLo + delta));
        return { ...d, a: nextLo, b: nextLo + span };
      }
      if (d.mode === "resize-l") {
        const nextLo = Math.max(0, Math.min(d.origHi, i));
        return { ...d, a: nextLo, b: d.origHi };
      }
      const nextHi = Math.min(n - 1, Math.max(d.origLo, i));
      return { ...d, a: d.origLo, b: nextHi };
    });
  };

  const playMs = playheadTs ? Date.parse(playheadTs) : NaN;
  const playX = Number.isFinite(playMs) && n > 0 ? xOf(playMs) : null;

  const nowForPresetMatch = Date.now();
  const activePreset =
    presets.find((p) => {
      if (p.id === "all") return !dateFrom && !dateTo;
      return !dateTo && dateFrom === computePresetFrom(p.days, nowForPresetMatch);
    })?.id || null;

  let readout = "";
  if (data && hoverIdx != null && hoverIdx < n && !drag) {
    const sum = PROVIDER_ORDER.reduce(
      (acc, f) => acc + (mutedFamilies.has(f) ? 0 : data.providers[f]?.[hoverIdx] || 0),
      0
    );
    readout = `${shortDay(starts[hoverIdx])} · ${sum.toLocaleString("en-US")}`;
  } else if (drag && n > 0) {
    const lo = Math.min(drag.a, drag.b);
    const hi = Math.max(drag.a, drag.b);
    readout = `${shortDay(starts[lo])} to ${shortDay((hi + 1 < n ? starts[hi + 1] : axisEnd) - DAY_MS)}`;
  } else if (hasRange && !activePreset) {
    readout = `${fromMs != null ? shortDay(fromMs) : "Start"} to ${toMs != null ? shortDay(toMs) : "now"}`;
  }

  const untimed = data?.untimed.total ?? 0;
  const untimedTitle = data
    ? `${untimed.toLocaleString("en-US")} ${noun} without a timestamp. ` +
      PROVIDER_ORDER.filter((f) => (data.untimed.providers[f] || 0) > 0)
        .map((f) => `${PROVIDER_FAMILIES[f].name} ${data.untimed.providers[f].toLocaleString("en-US")}`)
        .join(", ")
    : "";

  const summary = data
    ? PROVIDER_ORDER.map(
        (f) => `${PROVIDER_FAMILIES[f].name} ${(data.providerTotals[f] || 0).toLocaleString("en-US")}`
      ).join(", ")
    : "Loading";

  return (
    <section className="lh tf-stage" aria-label={`${noun} over time by provider`}>
      <div className="lh-heads" role="group" aria-label="Providers. Click mutes a row, Option-click shows only that row.">
        {PROVIDER_ORDER.map((family) => {
          const info = PROVIDER_FAMILIES[family];
          const muted = mutedFamilies.has(family);
          const total = data?.providerTotals[family];
          return (
            <button
              key={family}
              type="button"
              className={`lh-head ${muted ? "is-muted" : ""}`}
              aria-pressed={!muted}
              aria-label={`${info.name}${muted ? ", muted" : ""}`}
              title={`${info.name}${total != null ? `: ${total.toLocaleString("en-US")} ${noun}` : ""}. Click to ${
                muted ? "show" : "mute"
              }, Option-click to show only ${info.name}.`}
              onClick={(e) => onToggleFamily(family, e.altKey)}
            >
              {info.mascotSrc ? (
                <img src={info.mascotSrc} alt="" width={ROW_H} height={ROW_H} draggable={false} />
              ) : (
                <span className="lh-other-sq" aria-hidden="true" />
              )}
            </button>
          );
        })}
      </div>

      <div className="lh-notime" title={untimedTitle} aria-label={untimedTitle} role="img" />
      <div className="lh-notime-lbl mono">no time</div>

      <div
        className={`lh-plot ${drag?.mode === "move" ? "is-grabbing" : drag?.mode === "resize-l" || drag?.mode === "resize-r" ? "is-resizing" : ""}`}
        ref={plotRef}
        onPointerDown={(e) => startBrushGesture(e, "draw")}
        onPointerMove={(e) => {
          if (n === 0) return;
          const i = idxAt(e.clientX);
          if (drag) applyDragPointer(i);
          else setHoverIdx(i);
        }}
        onPointerUp={(e) => {
          if (!drag) return;
          if (plotRef.current?.hasPointerCapture(e.pointerId)) {
            plotRef.current.releasePointerCapture(e.pointerId);
          }
          const i = idxAt(e.clientX);
          if (drag.mode === "draw") {
            commitRange(drag.a, i);
          } else if (drag.mode === "move") {
            const span = drag.origHi - drag.origLo;
            const nextLo = Math.max(0, Math.min(Math.max(0, n - 1 - span), drag.origLo + (i - drag.anchorIdx)));
            commitRange(nextLo, nextLo + span);
          } else if (drag.mode === "resize-l") {
            commitRange(Math.max(0, Math.min(drag.origHi, i)), drag.origHi);
          } else {
            commitRange(drag.origLo, Math.min(n - 1, Math.max(drag.origLo, i)));
          }
          setDrag(null);
        }}
        onPointerCancel={() => setDrag(null)}
        onPointerLeave={() => setHoverIdx(null)}
        onDoubleClick={() => onRangeChange("", "")}
      >
        {error ? (
          <div className="lh-error">
            <span>Histogram unavailable: {error}</span>
            {onRetry && (
              <button type="button" className="tf-link" onClick={onRetry}>
                Retry
              </button>
            )}
          </div>
        ) : (
          <svg
            className="lh-svg"
            width={width}
            height={ROWS_H}
            viewBox={`0 0 ${Math.max(1, width)} ${ROWS_H}`}
            role="img"
            aria-label={`All-time ${noun} per ${data?.bucket || "week"}. ${summary}.`}
          >
            {bars}
          </svg>
        )}
        {showSel && width > 0 && (
          <>
            <span className="lh-dim" style={{ left: 0, width: Math.max(0, selLeft) }} aria-hidden="true" />
            <span
              className="lh-dim"
              style={{ left: selLeft + selW, width: Math.max(0, width - selLeft - selW) }}
              aria-hidden="true"
            />
            <div
              className={`lh-sel ${drag?.mode === "move" ? "is-grabbing" : ""}`}
              style={{ left: selLeft, width: selW }}
              title="Drag window to pan date range. Drag left or right edge to resize. Double-click to clear."
              onPointerDown={(e) => startBrushGesture(e, "move")}
              onDoubleClick={(e) => {
                e.stopPropagation();
                onRangeChange("", "");
              }}
            >
              <span
                className="lh-sel-handle is-left"
                title="Resize start date"
                onPointerDown={(e) => startBrushGesture(e, "resize-l")}
              />
              <span
                className="lh-sel-handle is-right"
                title="Resize end date"
                onPointerDown={(e) => startBrushGesture(e, "resize-r")}
              />
            </div>
          </>
        )}
        {playX != null && <span className="lh-playhead" style={{ left: playX }} aria-hidden="true" />}
      </div>

      <div className="lh-axis mono">
        {yearMarks
          .filter((m) => m.pct < (readout ? 74 : 84))
          .map((m) => (
            <span key={m.year} className="lh-year" style={{ left: `${m.pct}%` }}>
              {m.year}
            </span>
          ))}
        <div className="lh-axis-right">
          {readout && <span className="lh-readout">{readout}</span>}
          <div className="tf-seg" role="group" aria-label="Time range">
            {presets.map((p) => (
              <button
                key={p.id}
                type="button"
                data-log-window={p.id}
                aria-pressed={activePreset === p.id}
                onClick={() => onRangeChange(computePresetFrom(p.days), "")}
              >
                {p.label}
              </button>
            ))}
          </div>
        </div>
      </div>
    </section>
  );
};

interface KindBarProps {
  data: EventsHistogramResponse | null;
  active: EventKindCategoryId | null;
  onToggle: (id: EventKindCategoryId) => void;
}

/**
 * Seven segments sized by each kind's share of the corpus. All seven show at rest.
 * A kind's name and count print beside its glyph on hover and while it is the active filter.
 */
export const KindBar: React.FC<KindBarProps> = ({ data, active, onToggle }) => {
  const [hovered, setHovered] = useState<EventKindCategoryId | null>(null);
  const counts = useMemo(() => {
    const map = new Map<string, number>();
    for (const k of data?.kinds || []) map.set(k.id, k.count);
    return map;
  }, [data]);
  const other = data?.otherKinds.count || 0;
  const total = KIND_CATEGORIES.reduce((acc, k) => acc + (counts.get(k.id) || 0), 0) + other;
  const otherTitle = data
    ? `${other.toLocaleString("en-US")} events of other kinds: ` +
      data.otherKinds.values.map((v) => `${v.role || "no role"}/${v.kind || "no kind"} ${v.count.toLocaleString("en-US")}`).join(", ")
    : "";

  let running = 0;
  return (
    <div className={`kb ${active ? "has-active" : ""}`} role="group" aria-label="Event kinds by share">
      {KIND_CATEGORIES.map((cat) => {
        const count = counts.get(cat.id) || 0;
        const mid = total > 0 ? (running + count / 2) / total : 0;
        running += count;
        const isActive = active === cat.id;
        const labelled = isActive || hovered === cat.id;
        return (
          <button
            key={cat.id}
            type="button"
            className={`kb-seg ${isActive ? "is-active" : ""} ${labelled ? "is-labelled" : ""} ${
              mid > 0.6 ? "label-left" : ""
            }`}
            style={{ flexGrow: Math.max(count, total * 0.012), flexBasis: 0 }}
            data-kind={cat.id}
            aria-pressed={isActive}
            aria-label={`${cat.label}, ${count.toLocaleString("en-US")} events`}
            onClick={() => onToggle(cat.id)}
            onMouseEnter={() => setHovered(cat.id)}
            onMouseLeave={() => setHovered((h) => (h === cat.id ? null : h))}
            onFocus={() => setHovered(cat.id)}
            onBlur={() => setHovered((h) => (h === cat.id ? null : h))}
          >
            <span className="kb-mark">
              <KindGlyph id={cat.id} />
              {labelled && (
                <span className="kb-label">
                  {cat.label} <span className="mono">{fmtCompactCount(count)}</span>
                </span>
              )}
            </span>
            <i className="kb-fill" />
          </button>
        );
      })}
      {other > 0 && (
        <span
          className="kb-other"
          style={{ flexGrow: Math.max(other, total * 0.006), flexBasis: 0 }}
          title={otherTitle}
          role="img"
          aria-label={otherTitle}
        >
          <i className="kb-fill tf-hatch" />
        </span>
      )}
    </div>
  );
};
