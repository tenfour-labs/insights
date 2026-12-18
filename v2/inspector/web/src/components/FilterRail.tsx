import React, { useState } from "react";
import { AnimatePresence, motion } from "motion/react";
import { Boxes, RotateCcw, X } from "lucide-react";
import { getProductBrand } from "../brandAssets";
import type { CorpusMeta, CurationStatus, FilterState, ViewMode } from "../types";
import { fmtNum } from "./Stamps";

interface Props {
  meta: CorpusMeta | null;
  mode: ViewMode;
  filters: FilterState;
  updateFilters: (patch: Partial<FilterState>) => void;
  onReset: () => void;
  open: boolean;
  onClose: () => void;
}

function toggleInList(list: string[], val: string): string[] {
  return list.includes(val) ? list.filter((x) => x !== val) : [...list, val];
}

const SHEET_EASE: [number, number, number, number] = [0.32, 0.72, 0, 1];

export const FilterRail: React.FC<Props> = ({
  meta,
  mode,
  filters,
  updateFilters,
  onReset,
  open,
  onClose,
}) => {
  const [ruleSearch, setRuleSearch] = useState("");
  const facets = meta?.facets;
  const ns = meta?.notesSummary;

  const filteredRules = (facets?.rules || []).filter(
    (r) => !ruleSearch || r.value.toLowerCase().includes(ruleSearch.toLowerCase())
  );

  return (
    <AnimatePresence>
      {open && (
        <>
          <motion.div
            key="filter-backdrop"
            className="sheet-backdrop"
            initial={{ opacity: 0 }}
            animate={{ opacity: 1 }}
            exit={{ opacity: 0 }}
            transition={{ duration: 0.2 }}
            onClick={onClose}
          />
          <motion.aside
            key="filter-sheet"
            className="filter-sheet"
            aria-label="Refine corpus filters"
            initial={{ opacity: 0, transform: "translateX(-24px)" }}
            animate={{ opacity: 1, transform: "translateX(0px)" }}
            exit={{ opacity: 0, transform: "translateX(-24px)" }}
            transition={{ duration: 0.24, ease: SHEET_EASE }}
          >
            <div className="filter-rail-header">
              <span className="sheet-heading">Refine</span>
              <div style={{ display: "flex", alignItems: "center", gap: 6 }}>
                <button type="button" className="reset-btn" onClick={onReset}>
                  <RotateCcw size={12} /> Reset
                </button>
                <button
                  type="button"
                  className="tf-icon-btn sm"
                  onClick={onClose}
                  aria-label="Close filters"
                >
                  <X size={14} />
                </button>
              </div>
            </div>

            <div className="filter-rail-scroll">
              {mode === "messages" && (
                <div className="facet-group">
                  <div className="facet-heading">Scope</div>
                  <div className="segmented">
                    <button
                      type="button"
                      className={`seg-btn ${filters.scope === "human_messages" ? "active" : ""}`}
                      onClick={() => updateFilters({ scope: "human_messages", offset: 0 })}
                    >
                      Human (<span className="num">62k</span>)
                    </button>
                    <button
                      type="button"
                      className={`seg-btn ${filters.scope === "all_decisions" ? "active" : ""}`}
                      onClick={() => updateFilters({ scope: "all_decisions", offset: 0 })}
                    >
                      All (<span className="num">263k</span>)
                    </button>
                  </div>
                </div>
              )}

              {/* Exact Product Facet (with real mini mascots) */}
              <div className="facet-group">
                <div className="facet-heading">
                  <span>Source Product</span>
                  {filters.products.length > 0 && (
                    <span className="facet-active-pill num">{filters.products.length}</span>
                  )}
                </div>
                <div className="facet-list">
                  {(facets?.products || []).map((p) => {
                    const selected = filters.products.includes(p.value);
                    const b = getProductBrand(p.value);
                    return (
                      <button
                        key={p.value}
                        type="button"
                        className={`facet-row ${selected ? "selected" : ""}`}
                        style={{ "--item-rgb": b.accentRgb } as React.CSSProperties}
                        onClick={() =>
                          updateFilters({
                            products: toggleInList(filters.products, p.value),
                            offset: 0,
                          })
                        }
                      >
                        <span className="facet-name-with-icon">
                          {b.mascotSrc ? (
                            <img src={b.mascotSrc} alt="" width={18} height={18} draggable={false} />
                          ) : (
                            <Boxes size={15} strokeWidth={1.65} />
                          )}
                          <span className="facet-name">{p.value}</span>
                        </span>
                        <span className="facet-count num">
                          {mode === "sessions" ? fmtNum(p.sessions) : fmtNum(p.events)}
                        </span>
                      </button>
                    );
                  })}
                </div>
              </div>

              {/* Personal Overrides & Curation */}
              <div className="facet-group">
                <div className="facet-heading">
                  <span>My Overrides</span>
                  {ns && ns.total > 0 && <span className="facet-active-pill num">{ns.total}</span>}
                </div>
                <select
                  className="rail-select"
                  value={filters.authorOverride}
                  onChange={(e) =>
                    updateFilters({
                      authorOverride: e.target.value as FilterState["authorOverride"],
                      offset: 0,
                    })
                  }
                >
                  <option value="">Author override: Any</option>
                  <option value="any">Any override ({ns?.authorOverridesTotal || 0})</option>
                  <option value="darrell">Marked Me</option>
                  <option value="notDarrell">Marked Not Me (Agent)</option>
                  <option value="unsure">Marked Unsure</option>
                </select>
                <div className="rail-grid-2">
                  <select
                    className="rail-select"
                    value={filters.sftStatus}
                    onChange={(e) =>
                      updateFilters({ sftStatus: e.target.value as CurationStatus, offset: 0 })
                    }
                  >
                    <option value="">SFT: Any</option>
                    <option value="include">SFT Keep</option>
                    <option value="exclude">SFT Drop</option>
                  </select>
                  <select
                    className="rail-select"
                    value={filters.evalStatus}
                    onChange={(e) =>
                      updateFilters({ evalStatus: e.target.value as CurationStatus, offset: 0 })
                    }
                  >
                    <option value="">Eval: Any</option>
                    <option value="include">Eval Keep</option>
                    <option value="exclude">Eval Drop</option>
                  </select>
                </div>
                <label className="check-row">
                  <input
                    type="checkbox"
                    checked={filters.ruleBug}
                    onChange={(e) => updateFilters({ ruleBug: e.target.checked, offset: 0 })}
                  />
                  <span>Rule bugs flagged ({ns?.ruleBugs || 0})</span>
                </label>
                <label className="check-row">
                  <input
                    type="checkbox"
                    checked={filters.hasNotes}
                    onChange={(e) => updateFilters({ hasNotes: e.target.checked, offset: 0 })}
                  />
                  <span>Any reviewed or noted</span>
                </label>
              </div>

              {/* Date Range */}
              <div className="facet-group">
                <div className="facet-heading">Date Range (UTC)</div>
                <div className="rail-grid-2">
                  <input
                    type="date"
                    className="rail-input num"
                    value={filters.dateFrom}
                    onChange={(e) => updateFilters({ dateFrom: e.target.value, offset: 0 })}
                    aria-label="Date from"
                  />
                  <input
                    type="date"
                    className="rail-input num"
                    value={filters.dateTo}
                    onChange={(e) => updateFilters({ dateTo: e.target.value, offset: 0 })}
                    aria-label="Date to"
                  />
                </div>
              </div>

              {/* Model */}
              <div className="facet-group">
                <div className="facet-heading">Model</div>
                <select
                  className="rail-select"
                  value={filters.model}
                  onChange={(e) => updateFilters({ model: e.target.value, offset: 0 })}
                >
                  <option value="">All models</option>
                  {(facets?.models || []).map((m) => (
                    <option key={m.value} value={m.value}>
                      {m.value} ({fmtNum(m.count)})
                    </option>
                  ))}
                </select>
              </div>

              {mode === "sessions" && (
                <>
                  <div className="facet-group">
                    <div className="facet-heading">Session Tree</div>
                    <div className="segmented">
                      {(
                        [
                          ["all", "All"],
                          ["roots", "Roots"],
                          ["hasChildren", "Parents"],
                          ["children", "Child"],
                        ] as const
                      ).map(([val, label]) => (
                        <button
                          key={val}
                          type="button"
                          className={`seg-btn ${filters.tree === val ? "active" : ""}`}
                          onClick={() => updateFilters({ tree: val, offset: 0 })}
                        >
                          {label}
                        </button>
                      ))}
                    </div>
                  </div>

                  <div className="facet-group">
                    <div className="facet-heading">Subagents</div>
                    <div className="segmented">
                      {(
                        [
                          ["all", "All"],
                          ["exclude", "Main"],
                          ["only", "Subagents"],
                        ] as const
                      ).map(([val, label]) => (
                        <button
                          key={val}
                          type="button"
                          className={`seg-btn ${filters.isSubagent === val ? "active" : ""}`}
                          onClick={() => updateFilters({ isSubagent: val, offset: 0 })}
                        >
                          {label}
                        </button>
                      ))}
                    </div>
                  </div>
                </>
              )}

              {mode === "messages" && (
                <>
                  <div className="facet-group">
                    <div className="facet-heading">Pipeline Author</div>
                    <div className="facet-list" style={{ maxHeight: 112 }}>
                      {(facets?.authors || []).map((a) => {
                        const selected = filters.authors.includes(a.value);
                        return (
                          <button
                            key={a.value}
                            type="button"
                            className={`facet-row ${selected ? "selected" : ""}`}
                            onClick={() =>
                              updateFilters({
                                authors: toggleInList(filters.authors, a.value),
                                offset: 0,
                              })
                            }
                          >
                            <span className="facet-name">{a.value}</span>
                            <span className="facet-count num">{fmtNum(a.count)}</span>
                          </button>
                        );
                      })}
                    </div>
                  </div>

                  {filters.scope === "human_messages" && (
                    <>
                      <div className="facet-group">
                        <div className="facet-heading">Canonical &amp; Path</div>
                        <div className="rail-grid-2">
                          <select
                            className="rail-select"
                            value={filters.isCanonical}
                            onChange={(e) =>
                              updateFilters({
                                isCanonical: e.target.value as FilterState["isCanonical"],
                                offset: 0,
                              })
                            }
                          >
                            <option value="all">Canonical: Any</option>
                            <option value="true">Canonical</option>
                            <option value="false">Copy Only</option>
                          </select>
                          <select
                            className="rail-select"
                            value={filters.onMainPath}
                            onChange={(e) =>
                              updateFilters({
                                onMainPath: e.target.value as FilterState["onMainPath"],
                                offset: 0,
                              })
                            }
                          >
                            <option value="all">Path: Any</option>
                            <option value="true">Main Path</option>
                            <option value="false">Off-Branch</option>
                          </select>
                        </div>
                      </div>

                      <div className="facet-group">
                        <div className="facet-heading">BenchmarkV1</div>
                        <div className="rail-grid-2">
                          <select
                            className="rail-select"
                            value={filters.benchmarkSplits[0] || ""}
                            onChange={(e) =>
                              updateFilters({
                                benchmarkSplits: e.target.value ? [e.target.value] : [],
                                offset: 0,
                              })
                            }
                          >
                            <option value="">All splits</option>
                            <option value="train">train</option>
                            <option value="valid">valid</option>
                            <option value="test">test</option>
                            <option value="none">not exported</option>
                          </select>
                          <select
                            className="rail-select"
                            value={filters.dataClasses[0] || ""}
                            onChange={(e) =>
                              updateFilters({
                                dataClasses: e.target.value ? [e.target.value] : [],
                                offset: 0,
                              })
                            }
                          >
                            <option value="">All privacy</option>
                            <option value="cloudSafe">cloudSafe</option>
                            <option value="localOnly">localOnly</option>
                          </select>
                        </div>
                      </div>
                    </>
                  )}

                  <div className="facet-group">
                    <div className="facet-heading">Classifier Rule</div>
                    <input
                      type="text"
                      className="rail-input"
                      placeholder="Filter rules..."
                      value={ruleSearch}
                      onChange={(e) => setRuleSearch(e.target.value)}
                    />
                    <div className="facet-list" style={{ maxHeight: 132 }}>
                      {filteredRules.map((r) => {
                        const selected = filters.rules.includes(r.value);
                        return (
                          <button
                            key={r.value}
                            type="button"
                            className={`facet-row ${selected ? "selected" : ""}`}
                            onClick={() =>
                              updateFilters({ rules: toggleInList(filters.rules, r.value), offset: 0 })
                            }
                          >
                            <span className="facet-name" title={r.value}>
                              {r.value}
                            </span>
                            <span className="facet-count num">{fmtNum(r.count)}</span>
                          </button>
                        );
                      })}
                    </div>
                  </div>
                </>
              )}

              {mode === "events" && (
                <>
                  <div className="facet-group">
                    <div className="facet-heading">Tool Name</div>
                    <input
                      type="text"
                      className="rail-input"
                      placeholder="e.g. exec_command, Bash, Edit..."
                      value={filters.tool}
                      onChange={(e) => updateFilters({ tool: e.target.value, offset: 0 })}
                    />
                  </div>

                  <div className="facet-group">
                    <div className="facet-heading">Session ID</div>
                    <input
                      type="text"
                      className="rail-input"
                      placeholder="Filter by session UUID..."
                      value={filters.sessionId}
                      onChange={(e) => updateFilters({ sessionId: e.target.value, offset: 0 })}
                    />
                  </div>

                  <div className="facet-group">
                    <div className="facet-heading">Role</div>
                    <div className="facet-list" style={{ maxHeight: 120 }}>
                      {(facets?.roles || []).map((r) => {
                        const selected = filters.roles.includes(r.value);
                        return (
                          <button
                            key={r.value}
                            type="button"
                            className={`facet-row ${selected ? "selected" : ""}`}
                            onClick={() =>
                              updateFilters({ roles: toggleInList(filters.roles, r.value), offset: 0 })
                            }
                          >
                            <span className="facet-name">{r.value}</span>
                            <span className="facet-count num">{fmtNum(r.count)}</span>
                          </button>
                        );
                      })}
                    </div>
                  </div>

                  <div className="facet-group">
                    <div className="facet-heading">Event Kind</div>
                    <div className="facet-list" style={{ maxHeight: 144 }}>
                      {(facets?.kinds || []).map((k) => {
                        const selected = filters.kinds.includes(k.value);
                        return (
                          <button
                            key={k.value}
                            type="button"
                            className={`facet-row ${selected ? "selected" : ""}`}
                            onClick={() =>
                              updateFilters({ kinds: toggleInList(filters.kinds, k.value), offset: 0 })
                            }
                          >
                            <span className="facet-name">{k.value}</span>
                            <span className="facet-count num">{fmtNum(k.count)}</span>
                          </button>
                        );
                      })}
                    </div>
                  </div>
                </>
              )}
            </div>
          </motion.aside>
        </>
      )}
    </AnimatePresence>
  );
};
