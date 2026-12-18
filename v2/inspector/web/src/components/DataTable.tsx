import React, { useEffect, useMemo, useRef, useState } from "react";
import { CheckSquare, ChevronLeft, ChevronRight, GitBranch, Square } from "lucide-react";
import { PROVIDER_ORDER, familyOfProduct, getProductBrand, shortModelTag } from "../brandAssets";
import type {
  CorpusMeta,
  EventKindCategoryId,
  EventsHistogramResponse,
  FilterState,
  MessageRow,
  ProviderFamilyId,
  RawEventRow,
  SessionRow,
  ViewMode,
} from "../types";
import { WarehouseSetupPanel } from "./ErrorBoundary";
import { KIND_CATEGORIES, KindGlyph, activeKindCategory, kindCategoryOf, kindLabel } from "./KindGlyph";
import { KindBar, LogsHistogram, TIME_PRESETS } from "./LogsHistogram";
import { compactTime, fmtNum } from "./Stamps";

interface Props {
  mode: Exclude<ViewMode, "reconstruct">;
  meta: CorpusMeta | null;
  total: number;
  loading: boolean;
  error: string | null;
  filters: FilterState;
  updateFilters: (patch: Partial<FilterState>) => void;
  onResetFilters: () => void;
  activeFilterCount: number;
  sessions: SessionRow[];
  messages: MessageRow[];
  events: RawEventRow[];
  histogram: EventsHistogramResponse | null;
  histogramError: string | null;
  onRetryHistogram?: () => void;
  focusedIdx: number;
  setFocusedIdx: (i: number) => void;
  inspectedEventId: string | null;
  selectedIds: Set<string>;
  selectAllMatching: boolean;
  onToggleSelectItem: (id: string, idx: number, shiftKey: boolean) => void;
  onSelectPage: () => void;
  onSelectAllMatching: () => void;
  onClearSelection: () => void;
  onOpenSession: (product: string, sessionId: string, focusSeq?: number) => void;
  onInspectEvent: (eventId: string) => void;
  onRefreshMeta?: () => Promise<unknown> | void;
  metaRefreshing?: boolean;
}

/** The events endpoint stops paging at this row. */
const MAX_EVENT_OFFSET = 1_000_000;
const LEN_BAR_MAX = 80;
const MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];

/** Length bar width on a log scale: 80 * log10(chars) / log10(250,000). */
function lenBarWidth(chars: number): number {
  if (chars <= 0) return 0;
  const w = (LEN_BAR_MAX * Math.log10(Math.max(1, chars))) / Math.log10(250_000);
  return Math.max(2, Math.min(LEN_BAR_MAX, Math.round(w)));
}

function dayLabel(iso: string | null): string {
  if (!iso) return "no time";
  const y = Number(iso.slice(0, 4));
  const m = Number(iso.slice(5, 7));
  const d = Number(iso.slice(8, 10));
  if (!y || !m || !d) return iso.slice(0, 10);
  return `${MONTHS[m - 1]} ${d}, ${y}`;
}

function providerFamily(product: string): ProviderFamilyId {
  return familyOfProduct(product);
}

type LogUnitId = "prompt" | "reply" | "thinking" | "tool-call" | "tool-result" | "system" | "meta";

function classifyLogUnit(role: string, kind: string): { id: LogUnitId; label: string } {
  if (kind === "thinking") return { id: "thinking", label: "Reasoning" };
  if (kind === "tool_call") return { id: "tool-call", label: "Tool Call" };
  if (kind === "tool_result" || role === "tool") return { id: "tool-result", label: "Tool Result" };
  if (
    role === "system" ||
    role === "developer" ||
    kind === "system_prompt" ||
    kind === "system_message" ||
    kind === "context_injection" ||
    kind === "compaction_summary"
  ) {
    return { id: "system", label: "System" };
  }
  if (role === "meta" || kind === "meta" || kind === "interrupt" || kind === "feedback") {
    return { id: "meta", label: "Meta" };
  }
  if (role === "user") return { id: "prompt", label: "Prompt" };
  return { id: "reply", label: "Reply" };
}

interface Mark {
  tone: "crimson" | "brass" | "jade" | "ink";
  title: string;
}

const RowMarks: React.FC<{ marks: Mark[] }> = ({ marks }) =>
  marks.length === 0 ? (
    <span className="lt-marks" />
  ) : (
    <span className="lt-marks">
      {marks.map((m, i) => (
        <span
          key={i}
          className={`tf-dot is-${m.tone === "ink" ? "ink" : m.tone}`}
          title={m.title}
          role="img"
          aria-label={m.title}
        />
      ))}
    </span>
  );

export const DataTable: React.FC<Props> = ({
  mode,
  meta,
  total,
  loading,
  error,
  filters,
  updateFilters,
  onResetFilters,
  activeFilterCount,
  sessions,
  messages,
  events,
  histogram,
  histogramError,
  onRetryHistogram,
  focusedIdx,
  setFocusedIdx,
  inspectedEventId,
  selectedIds,
  selectAllMatching,
  onToggleSelectItem,
  onSelectPage,
  onSelectAllMatching,
  onClearSelection,
  onOpenSession,
  onInspectEvent,
  onRefreshMeta,
  metaRefreshing,
}) => {
  const scrollRef = useRef<HTMLDivElement | null>(null);
  const [playheadTs, setPlayheadTs] = useState<string | null>(null);

  useEffect(() => {
    if (focusedIdx < 0 || !scrollRef.current) return;
    const row = scrollRef.current.querySelector<HTMLElement>(`[data-row-idx="${focusedIdx}"]`);
    row?.scrollIntoView({ block: "nearest" });
  }, [focusedIdx]);

  const pageStart = total === 0 ? 0 : filters.offset + 1;
  const pageEnd = Math.min(total, filters.offset + filters.limit);
  const canPrev = filters.offset > 0;
  const atEventCap = mode === "events" && filters.offset + filters.limit > MAX_EVENT_OFFSET;
  const canNext = filters.offset + filters.limit < total && !atEventCap;

  const selectableMode = mode === "messages" || mode === "events";
  const pageIds =
    mode === "messages" ? messages.map((m) => m.id) : mode === "events" ? events.map((e) => e.eventId) : [];
  const allPageSelected = pageIds.length > 0 && pageIds.every((id) => selectedIds.has(id));

  const sortOptions: string[][] =
    mode === "sessions"
      ? [
          ["last_ts_desc", "Newest"],
          ["last_ts_asc", "Oldest"],
          ["events_desc", "Most events"],
          ["prompts_desc", "Most prompts"],
          ["first_ts_desc", "Created"],
        ]
      : mode === "messages"
      ? [
          ...(filters.q && filters.searchMode === "fts" ? [["relevance", "Relevance"]] : []),
          ["ts_desc", "Newest"],
          ["ts_asc", "Oldest"],
          ["chars_desc", "Longest"],
          ["chars_asc", "Shortest"],
        ]
      : [
          ["ts_desc", "Newest"],
          ["ts_asc", "Oldest"],
          ["seq_asc", "Sequence"],
        ];

  /* Provider rows: every product the warehouse holds maps to one of the five families. */
  const productsByFamily = useMemo(() => {
    const map = new Map<ProviderFamilyId, string[]>();
    for (const f of PROVIDER_ORDER) map.set(f, []);
    for (const p of meta?.facets.products || []) {
      map.get(familyOfProduct(p.value))?.push(p.value);
    }
    return map;
  }, [meta]);

  const mutedFamilies = useMemo(() => {
    const muted = new Set<ProviderFamilyId>();
    if (filters.products.length === 0) return muted;
    const on = new Set(filters.products.map((p) => familyOfProduct(p)));
    for (const f of PROVIDER_ORDER) if (!on.has(f)) muted.add(f);
    return muted;
  }, [filters.products]);

  const handleToggleFamily = (family: ProviderFamilyId, solo: boolean) => {
    const all = PROVIDER_ORDER.flatMap((f) => productsByFamily.get(f) || []);
    const mine = productsByFamily.get(family) || [];
    if (mine.length === 0) return;
    const current = new Set(filters.products.length > 0 ? filters.products : all);
    const onlyMine = current.size === mine.length && mine.every((p) => current.has(p));
    let next: string[];
    if (solo) {
      next = onlyMine ? [] : mine;
    } else if (mutedFamilies.has(family)) {
      next = all.filter((p) => current.has(p) || mine.includes(p));
    } else {
      next = all.filter((p) => current.has(p) && !mine.includes(p));
    }
    if (next.length === 0 || next.length === all.length) next = [];
    updateFilters({ products: next, offset: 0 });
  };

  const activeKind = mode === "events" ? activeKindCategory(filters.kinds, filters.roles) : null;
  const handleToggleKind = (id: EventKindCategoryId) => {
    const cat = KIND_CATEGORIES.find((k) => k.id === id);
    if (!cat) return;
    if (activeKind === id) updateFilters({ kinds: [], roles: [], offset: 0 });
    else updateFilters({ kinds: [...cat.kinds], roles: [...cat.roles], offset: 0 });
  };

  const noun =
    mode === "sessions"
      ? "threads"
      : mode === "messages"
      ? filters.scope === "all_decisions"
        ? "decisions"
        : "prompts"
      : "events";

  const rowCount = mode === "sessions" ? sessions.length : mode === "messages" ? messages.length : events.length;
  // Before the local warehouse is built there is nothing to chart or list, so the setup panel stands alone.
  const warehouseMissing = meta?.warehouseReady === false;

  const selectCell = (id: string, idx: number, isSelected: boolean, label: string) => (
    <button
      type="button"
      className={`lt-sel ${isSelected ? "is-checked" : ""}`}
      onClick={(e) => {
        e.stopPropagation();
        onToggleSelectItem(id, idx, e.shiftKey);
      }}
      aria-pressed={isSelected}
      aria-label={label}
      title="Select for a batch action (X). Shift-click selects a range."
    >
      {isSelected ? <CheckSquare size={13} strokeWidth={2} /> : <Square size={13} strokeWidth={1.6} />}
    </button>
  );

  const dayRow = (iso: string | null, prevIso: string | null | undefined, idx: number) => {
    const day = iso ? iso.slice(0, 10) : "";
    const prevDay = prevIso ? prevIso.slice(0, 10) : "";
    if (idx > 0 && day === prevDay) return null;
    return (
      <div className="lt-day mono" key={`day-${idx}`} role="presentation">
        {dayLabel(iso)}
      </div>
    );
  };

  return (
    <div className={`lt lt-${mode}`}>
      {!warehouseMissing && (
        <LogsHistogram
          data={histogram}
          error={histogramError}
          onRetry={onRetryHistogram}
          noun={mode === "messages" ? (filters.scope === "all_decisions" ? "decisions" : "prompts") : "events"}
          mutedFamilies={mutedFamilies}
          onToggleFamily={handleToggleFamily}
          dateFrom={filters.dateFrom}
          dateTo={filters.dateTo}
          presets={TIME_PRESETS}
          onRangeChange={(from, to) => updateFilters({ dateFrom: from, dateTo: to, offset: 0 })}
          playheadTs={playheadTs}
        />
      )}

      {warehouseMissing ? null : mode === "events" ? (
        <KindBar data={histogram} active={activeKind} onToggle={handleToggleKind} />
      ) : (
        <div className="lt-rule" aria-hidden="true" />
      )}

      {error && <div className="tf-note is-error">Query failed: {error}</div>}

      <div
        className={`lt-rows ${loading ? "is-loading" : ""}`}
        ref={scrollRef}
        role="list"
        aria-label={noun}
        aria-busy={loading}
        onMouseLeave={() => setPlayheadTs(null)}
      >
        {mode === "events" &&
          events.map((ev, idx) => {
            const isSelected = selectAllMatching || selectedIds.has(ev.eventId);
            const cat = kindCategoryOf(ev.role, ev.kind);
            const fam = providerFamily(ev.product);
            const unit = classifyLogUnit(ev.role, ev.kind);
            const marks: Mark[] = [];
            if (ev.secretKind) marks.push({ tone: "crimson", title: `Secret flagged: ${ev.secretKind}` });
            if (ev.note?.authorOverride) marks.push({ tone: "brass", title: `Author override: ${ev.note.authorOverride}` });
            if (ev.note?.note || (ev.note?.tags || []).length > 0)
              marks.push({ tone: "ink", title: `Your note: ${ev.note?.note || (ev.note?.tags || []).join(", ")}` });
            if (ev.labels.length > 0) marks.push({ tone: "ink", title: `${ev.labels.length} external labels` });
            return (
              <React.Fragment key={ev.eventId}>
                {filters.sort !== "seq_asc" && dayRow(ev.tsUtc, events[idx - 1]?.tsUtc, idx)}
                <div
                  role="listitem"
                  data-row-idx={idx}
                  className={`lt-row card-${fam} ${focusedIdx === idx ? "is-focused" : ""} ${isSelected ? "is-selected" : ""} ${
                    inspectedEventId === ev.eventId ? "is-open" : ""
                  }`}
                  onMouseEnter={() => setPlayheadTs(ev.tsUtc)}
                  onClick={(e) => {
                    if (e.shiftKey) {
                      e.preventDefault();
                      onToggleSelectItem(ev.eventId, idx, true);
                      return;
                    }
                    setFocusedIdx(idx);
                    onInspectEvent(ev.eventId);
                  }}
                >
                  {selectCell(ev.eventId, idx, isSelected, "Select event for a batch action")}
                  <span
                    className={`lt-unit-pill is-unit-${unit.id} mono`}
                    title={`${getProductBrand(ev.product).label} · ${kindLabel(cat)} (${ev.role}/${ev.kind})`}
                  >
                    {unit.label}
                  </span>
                  <span className="lt-model mono" title={ev.model || getProductBrand(ev.product).label}>
                    {shortModelTag(ev.model) || getProductBrand(ev.product).label}
                  </span>
                  <span className="lt-text">{ev.textPreview || "(structured payload)"}</span>
                  <RowMarks marks={marks} />
                  <span className="lt-len" title={`${fmtNum(ev.textLen)} chars`}>
                    <i style={{ width: lenBarWidth(ev.textLen) }} />
                  </span>
                  <span className="lt-time mono" title={ev.tsUtc || "no timestamp"}>
                    {compactTime(ev.tsUtc)}
                  </span>
                </div>
              </React.Fragment>
            );
          })}

        {mode === "messages" &&
          messages.map((m, idx) => {
            const isSelected = selectAllMatching || selectedIds.has(m.id);
            const fam = providerFamily(m.product);
            const override = m.note?.authorOverride || "";
            const marks: Mark[] = [];
            if (m.hasSecret || m.contextHasSecret) marks.push({ tone: "crimson", title: "Secret flagged" });
            if (m.piiKinds.length > 0) marks.push({ tone: "crimson", title: `PII flagged: ${m.piiKinds.join(", ")}` });
            if (override && override !== m.author)
              marks.push({
                tone: override === "darrell" ? "jade" : "brass",
                title: `Author override: ${override === "darrell" ? "me" : override === "notDarrell" ? "not me" : "unsure"}`,
              });
            if (m.note?.ruleBug) marks.push({ tone: "brass", title: "Rule bug flagged" });
            if (m.note?.note || (m.note?.tags || []).length > 0)
              marks.push({ tone: "ink", title: `Your note: ${m.note?.note || (m.note?.tags || []).join(", ")}` });
            if (m.labels.length > 0) marks.push({ tone: "ink", title: `${m.labels.length} external labels` });
            const model = m.modelAfter || m.modelBefore;
            const authorTitle =
              m.author === "darrell" ? "Written by me" : m.author === "unsure" ? "Author unsure" : "Not written by me";
            return (
              <React.Fragment key={m.id}>
                {(filters.sort === "ts_desc" || filters.sort === "ts_asc") && dayRow(m.tsUtc, messages[idx - 1]?.tsUtc, idx)}
                <div
                  role="listitem"
                  data-row-idx={idx}
                  className={`lt-row card-${fam} ${focusedIdx === idx ? "is-focused" : ""} ${isSelected ? "is-selected" : ""} ${
                    inspectedEventId === m.id ? "is-open" : ""
                  }`}
                  onMouseEnter={() => setPlayheadTs(m.tsUtc)}
                  onClick={(e) => {
                    if (e.shiftKey) {
                      e.preventDefault();
                      onToggleSelectItem(m.id, idx, true);
                      return;
                    }
                    setFocusedIdx(idx);
                    onInspectEvent(m.id);
                  }}
                >
                  {selectCell(m.id, idx, isSelected, "Select prompt for a batch action")}
                  <span className={`lt-kind ${m.author === "darrell" ? "" : "is-quiet"}`} title={authorTitle}>
                    <KindGlyph id={m.author === "darrell" ? "prompts" : "reasoning"} title={authorTitle} />
                  </span>
                  <span className="lt-model mono" title={model || getProductBrand(m.product).label}>
                    {shortModelTag(model) || getProductBrand(m.product).label}
                  </span>
                  <span className="lt-text">{m.textTyped || m.textRaw || "(empty)"}</span>
                  <RowMarks marks={marks} />
                  <span className="lt-len" title={`${fmtNum(m.chars)} chars`}>
                    <i style={{ width: lenBarWidth(m.chars) }} />
                  </span>
                  <span className="lt-time mono" title={m.tsUtc || "no timestamp"}>
                    {compactTime(m.tsUtc)}
                  </span>
                </div>
              </React.Fragment>
            );
          })}

        {mode === "sessions" &&
          sessions.map((s, idx) => {
            const fam = providerFamily(s.product);
            const marks: Mark[] = [];
            if (s.note) marks.push({ tone: "ink", title: `Your note: ${s.note.note || s.note.tags.join(", ")}` });
            const hasTree = s.isSubagent || s.childCount > 0;
            const treeTitle =
              s.childCount > 0
                ? `${s.childCount} child thread${s.childCount > 1 ? "s" : ""}`
                : s.isSubagent
                ? `Child thread of ${s.parentSessionId || "another thread"}`
                : "";
            const promptShare = s.events > 0 ? Math.min(1, s.darrellPrompts / s.events) : 0;
            const barW = lenBarWidth(s.events * 250);
            return (
              <React.Fragment key={s.key}>
                {(filters.sort === "last_ts_desc" || filters.sort === "last_ts_asc") &&
                  dayRow(s.lastTs, sessions[idx - 1]?.lastTs, idx)}
                <div
                  role="listitem"
                  data-row-idx={idx}
                  className={`lt-row card-${fam} ${focusedIdx === idx ? "is-focused" : ""}`}
                  onMouseEnter={() => setPlayheadTs(s.lastTs)}
                  onClick={() => {
                    setFocusedIdx(idx);
                    onOpenSession(s.product, s.sessionId);
                  }}
                >
                  <span className="lt-sel" aria-hidden="true" />
                  <span className="lt-kind is-quiet" title={treeTitle || getProductBrand(s.product).label}>
                    {hasTree && <GitBranch size={13} strokeWidth={1.6} aria-label={treeTitle} />}
                  </span>
                  <span className="lt-model mono" title={s.models.join(", ") || getProductBrand(s.product).label}>
                    {shortModelTag(s.models[0] || "") || getProductBrand(s.product).label}
                    {s.models.length > 1 ? ` +${s.models.length - 1}` : ""}
                  </span>
                  <span className="lt-text">{s.title || s.sessionId}</span>
                  <RowMarks marks={marks} />
                  <span
                    className="lt-len"
                    title={`${fmtNum(s.events)} events, ${fmtNum(s.darrellPrompts)} prompts by me`}
                  >
                    <i style={{ width: barW }}>
                      <b style={{ width: `${Math.round(promptShare * 100)}%` }} />
                    </i>
                  </span>
                  <span className="lt-time mono" title={s.lastTs || "no timestamp"}>
                    {compactTime(s.lastTs)}
                  </span>
                </div>
              </React.Fragment>
            );
          })}

        {warehouseMissing && !loading && rowCount === 0 && !error && (
          <WarehouseSetupPanel
            subject={mode === "sessions" ? "History" : mode === "messages" ? "Prompts" : "Logs"}
            onRefresh={() => {
              if (onRefreshMeta) {
                void onRefreshMeta();
                return;
              }
              const url = new URL(window.location.href);
              url.searchParams.set("mode", mode);
              window.location.assign(url.toString());
            }}
            refreshing={Boolean(metaRefreshing || loading)}
          />
        )}

        {!warehouseMissing && !loading && rowCount === 0 && !error && (
          <div className="tf-note">
            No matching {noun}.{" "}
            {activeFilterCount > 0 && (
              <button type="button" className="tf-link" onClick={onResetFilters}>
                Clear filters
              </button>
            )}
          </div>
        )}
      </div>

      {selectableMode && selectedIds.size > 0 && total > pageIds.length && (
        <div className="lt-banner">
          <span>
            {selectAllMatching
              ? total > 5000
                ? `A batch action applies to the first 5,000 of ${fmtNum(total)} matching rows.`
                : `All ${fmtNum(total)} matching rows are selected.`
              : `${fmtNum(selectedIds.size)} selected on this page.`}
          </span>
          {selectAllMatching ? (
            <button type="button" className="tf-link" onClick={onClearSelection}>
              Clear selection
            </button>
          ) : (
            <button type="button" className="tf-link" onClick={onSelectAllMatching}>
              Select all {fmtNum(Math.min(total, 5000))} matching
            </button>
          )}
        </div>
      )}

      <div className="lt-foot">
        <span className="mono lt-count" aria-live="polite">
          {fmtNum(pageStart)}-{fmtNum(pageEnd)} of {fmtNum(total)}
        </span>
        {selectableMode && pageIds.length > 0 && (
          <button
            type="button"
            className="tf-iconbtn"
            onClick={allPageSelected || selectedIds.size > 0 ? onClearSelection : onSelectPage}
            aria-label={selectedIds.size > 0 ? "Clear selection" : `Select the ${pageIds.length} rows on this page`}
            title={selectedIds.size > 0 ? "Clear selection" : `Select the ${pageIds.length} rows on this page`}
          >
            {allPageSelected ? <CheckSquare size={14} strokeWidth={1.8} /> : <Square size={14} strokeWidth={1.6} />}
          </button>
        )}
        {activeFilterCount > 0 && (
          <button type="button" className="tf-link lt-clear" onClick={onResetFilters}>
            Clear {activeFilterCount} {activeFilterCount === 1 ? "filter" : "filters"}
          </button>
        )}
        <span className="lt-foot-gap" />
        {atEventCap && (
          <span className="lt-cap">Paging stops at row 1,000,000. Narrow the range to go further.</span>
        )}
        <select
          className="lt-select"
          value={filters.sort}
          onChange={(e) => updateFilters({ sort: e.target.value, offset: 0 })}
          aria-label="Sort order"
        >
          {sortOptions.map(([v, lbl]) => (
            <option key={v} value={v}>
              {lbl}
            </option>
          ))}
        </select>
        <select
          className="lt-select mono"
          value={filters.limit}
          onChange={(e) => updateFilters({ limit: Number(e.target.value), offset: 0 })}
          aria-label="Rows per page"
        >
          {[25, 50, 100, 200].map((n) => (
            <option key={n} value={n}>
              {n}
            </option>
          ))}
        </select>
        <button
          type="button"
          className="tf-iconbtn"
          disabled={!canPrev}
          onClick={() => updateFilters({ offset: Math.max(0, filters.offset - filters.limit) })}
          aria-label="Previous page"
        >
          <ChevronLeft size={15} />
        </button>
        <button
          type="button"
          className="tf-iconbtn"
          disabled={!canNext}
          onClick={() => updateFilters({ offset: filters.offset + filters.limit })}
          aria-label="Next page"
        >
          <ChevronRight size={15} />
        </button>
      </div>
    </div>
  );
};
