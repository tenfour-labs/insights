import React, { useCallback, useEffect, useMemo, useState } from "react";
import { AnimatePresence, motion } from "motion/react";
import {
  CheckCircle2,
  ChevronRight,
  Database,
  Eye,
  EyeOff,
  Info,
  Lock,
  RefreshCw,
  ShieldCheck,
  X,
} from "lucide-react";
import { fetchIntegrity, fetchTeamups } from "../api";
import { getProductBrand } from "../brandAssets";
import type {
  CorpusMeta,
  IntegrityLedgerEntry,
  IntegrityResponse,
  TeamupRootSummary,
} from "../types";
import { ProductMascot } from "./MotionIcons";
import { compactDate, fmtNum, fmtTs } from "./Stamps";
import { Tip } from "./Tooltip";

interface Props {
  meta: CorpusMeta | null;
  showLabels?: boolean;
  onOpenTeamup: (rootId: string) => void;
  onQueryMs?: (ms: number) => void;
  onHealthChange?: (ok: boolean) => void;
}

function fmtBytes(bytes: number | null | undefined): string {
  if (bytes == null || bytes <= 0) return "0 B";
  if (bytes >= 1e9) return `${(bytes / 1e9).toFixed(2)} GB`;
  if (bytes >= 1e6) return `${(bytes / 1e6).toFixed(1)} MB`;
  if (bytes >= 1e3) return `${(bytes / 1e3).toFixed(1)} KB`;
  return `${bytes} B`;
}

function fmtUsd(val: number | null | undefined): string {
  if (val == null || Number.isNaN(val)) return "n/a";
  return `$${val.toFixed(5)}`;
}

function maskDisplay(val: string | null | undefined, cameraSafe: boolean, tag = "path"): string {
  if (!val) return "";
  if (!cameraSafe) return val;
  if (val.includes("/")) {
    const parts = val.split("/").filter(Boolean);
    const tail = parts.length > 0 ? parts[parts.length - 1] : tag;
    return `~/${tag}/${tail}`;
  }
  if (val.length > 14) return `${val.slice(0, 6)}...${val.slice(-4)}`;
  return `[${tag}]`;
}

function formatCategoryName(key: string): string {
  return key
    .replace(/([a-z])([A-Z])/g, "$1 $2")
    .replace(/(\d{4})(\d{2})(\d{2})/, " $1-$2-$3")
    .replace(/^./, (c) => c.toUpperCase());
}

export const VaultIntegrityView: React.FC<Props> = ({
  meta,
  showLabels = false,
  onOpenTeamup,
  onQueryMs,
  onHealthChange,
}) => {
  const [data, setData] = useState<IntegrityResponse | null>(null);
  const [teamups, setTeamups] = useState<TeamupRootSummary[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [cameraSafe, setCameraSafe] = useState(false);

  const [selectedBillingIdx, setSelectedBillingIdx] = useState(0);
  const [ledgerModalOpen, setLedgerModalOpen] = useState(false);
  const [ledgerProviderFilter, setLedgerProviderFilter] = useState<string | null>(null);
  const [restoreModalOpen, setRestoreModalOpen] = useState(false);

  const loadAll = useCallback(
    async (signal?: AbortSignal) => {
      setLoading(true);
      setError(null);
      try {
        const [integrityRes, teamupsRes] = await Promise.all([
          fetchIntegrity(signal),
          fetchTeamups(undefined, signal).catch(() => null),
        ]);
        setData(integrityRes);
        if (teamupsRes) setTeamups(teamupsRes.items);
        onQueryMs?.(integrityRes.queryMs);
        const healthy =
          integrityRes.invariants.enabledCount === integrityRes.invariants.totalCount &&
          integrityRes.invariants.totalCount >= 6 &&
          Boolean(integrityRes.restoreDrill.ok);
        onHealthChange?.(healthy);
      } catch (e) {
        if ((e as Error).name !== "AbortError") setError(String(e));
      } finally {
        if (!signal?.aborted) setLoading(false);
      }
    },
    [onHealthChange, onQueryMs]
  );

  useEffect(() => {
    const ac = new AbortController();
    void loadAll(ac.signal);
    return () => ac.abort();
  }, [loadAll]);

  useEffect(() => {
    if (!ledgerModalOpen && !restoreModalOpen) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        setLedgerModalOpen(false);
        setRestoreModalOpen(false);
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [ledgerModalOpen, restoreModalOpen]);

  const topSources = useMemo(() => {
    const products = meta?.facets.products || [];
    const sorted = [...products].sort((a, b) => b.events - a.events).slice(0, 6);
    const totalEvents = meta?.counts.events || sorted.reduce((s, p) => s + p.events, 0) || 1;
    return sorted.map((p) => {
      const sharePct = (p.events / totalEvents) * 100;
      return {
        ...p,
        brand: getProductBrand(p.value),
        sharePct,
        barPct: Math.min(100, Math.max(sharePct > 0 ? 0.5 : 0, Number(sharePct.toFixed(1)))),
      };
    });
  }, [meta]);

  const sortedCategories = useMemo(() => {
    const byCat = data?.rescueArchive.byCategory || {};
    return Object.entries(byCat)
      .map(([name, stat]) => ({
        name,
        files: Number(stat.files ?? stat.count ?? 0),
        bytes: Number(stat.bytes ?? 0),
      }))
      .sort((a, b) => b.bytes - a.bytes);
  }, [data]);

  const filteredLedgerEntries = useMemo(() => {
    const entries = data?.ledger.entries || [];
    if (!ledgerProviderFilter) return entries;
    return entries.filter((e) => (e.provider || "").toLowerCase() === ledgerProviderFilter);
  }, [data, ledgerProviderFilter]);

  const fpReplay = data?.restoreDrill.firstProofReplay || null;
  const fpBills = fpReplay?.claudeBilling || [];
  const activeFpBill = fpBills[selectedBillingIdx] || fpBills[0] || null;

  const allInvariantsOn =
    data != null &&
    data.invariants.totalCount > 0 &&
    data.invariants.enabledCount === data.invariants.totalCount;

  const readyTierCount = (data?.fourTierStack || []).filter(
    (t) => t.status === "active" || t.status === "verified" || t.status === "configured"
  ).length;

  // Proportional share bar from real warehouse event counts (top two products + remainder)
  const distShares = useMemo(() => {
    if (!meta || topSources.length === 0) {
      return {
        primary: { label: "Primary source", pct: 0 },
        secondary: { label: "Secondary source", pct: 0 },
        rest: { label: "Other products", pct: 100 },
      };
    }
    const p0 = topSources[0];
    const p1 = topSources[1];
    const pct0 = Math.max(0, Math.min(100, Math.round(p0.sharePct * 10) / 10));
    const pct1 = p1 ? Math.max(0, Math.min(100 - pct0, Math.round(p1.sharePct * 10) / 10)) : 0;
    const restPct = Math.max(0, Math.round((100 - pct0 - pct1) * 10) / 10);
    const otherCount = Math.max(0, meta.facets.products.length - (p1 ? 2 : 1));
    return {
      primary: { label: `${p0.brand.label} ${pct0}%`, pct: pct0 },
      secondary: { label: p1 ? `${p1.brand.label} ${pct1}%` : "Other 0%", pct: pct1 },
      rest: { label: `${otherCount} other products ${restPct}%`, pct: restPct },
    };
  }, [meta, topSources]);

  const quickReplayRoots = useMemo(() => teamups.slice(0, 4), [teamups]);

  return (
    <div className="sv-page vi-page">
      {/* Calm Header (matching mockup_04_vault_history.png) */}
      <header className="sv-header">
        <div className="sv-header-left">
          <h1 className="sv-title">Backups &amp; trace capture</h1>
          <div className="sv-subtitle">
            <span>
              Warehouse snapshot
              {meta?.dateRange.maxUtc ? ` · ${compactDate(meta.dateRange.maxUtc)}` : ""}
              {meta ? ` · ${fmtNum(meta.facets.products.length)} products` : ""}
            </span>
            {data && (
              <>
                <span className="sv-sep">·</span>
                <span className="num">
                  {data.invariants.enabledCount}/{data.invariants.totalCount} rules on
                </span>
              </>
            )}
          </div>
        </div>

        {/* Icon-first Utility Cluster with Hover <Tip> */}
        <div className="sv-head-actions">
          <Tip
            title="Capture Rules & Integrity Ledger"
            detail={
              data
                ? `${data.invariants.enabledCount}/${data.invariants.totalCount} active · ${fmtNum(data.ledger.totalCaughtCuts)} changes flagged for review`
                : "Inspect invariants.json and modelIntegrityLedger.jsonl"
            }
          >
            <button
              type="button"
              className={`sv-icon-pill ${showLabels ? "labels-on" : ""}`}
              onClick={() => {
                setLedgerProviderFilter(null);
                setLedgerModalOpen(true);
              }}
              aria-label="Inspect invariants and integrity ledger"
            >
              <ShieldCheck
                size={14.5}
                strokeWidth={1.75}
                style={{ color: allInvariantsOn ? "var(--tf-jade)" : "var(--tf-red)" }}
              />
              {showLabels && <span>Invariants</span>}
            </button>
          </Tip>

          <Tip
            title={cameraSafe ? "Camera Safe: On" : "Camera Safe: Off"}
            detail="Display mask hides local paths and IDs visually while leaving all files intact"
          >
            <button
              type="button"
              className={`sv-icon-pill ${cameraSafe ? "is-active" : ""} ${
                showLabels ? "labels-on" : ""
              }`}
              onClick={() => setCameraSafe((v) => !v)}
              aria-pressed={cameraSafe}
              aria-label="Toggle Camera Safe display mask"
            >
              {cameraSafe ? <EyeOff size={14.5} strokeWidth={1.75} /> : <Eye size={14.5} strokeWidth={1.75} />}
              {showLabels && <span>Camera Safe</span>}
            </button>
          </Tip>

          <Tip title="Refresh backups" detail="Re-read capture rules, integrity ledger, rescue archive, and restore check">
            <button
              type="button"
              className={`sv-icon-pill ${showLabels ? "labels-on" : ""}`}
              onClick={() => void loadAll()}
              aria-label="Refresh vault integrity"
            >
              <RefreshCw size={14.5} strokeWidth={1.75} className={loading ? "sv-spin" : ""} />
              {showLabels && <span>Refresh</span>}
            </button>
          </Tip>
        </div>
      </header>

      {error && <div className="sv-error-inline">{error}</div>}
      {loading && !data && (
        <div className="sv-loading-glass">Verifying capture stack, invariants, and restore proof...</div>
      )}

      {data && (
        <div className="vi-grid">
          {/* LEFT PANEL: Historical Coverage + Top Sources + Compact 4-Tier Strip */}
          <section className="sv-panel vi-coverage" aria-label="Historical coverage">
            <div className="sv-phead-bare">
              <h2 className="sv-panel-title">Historical coverage</h2>
              <div className="sv-phead-right">
                <Tip
                  title="4-Tier Local Capture Stack"
                  detail={`Claude cleanupPeriodDays=${data.claudeRetention.cleanupPeriodDays ?? "unset"}, Codex summary=${data.codexConfig.modelReasoningSummary || "unset"}, launchd ${data.launchd.loaded ? "loaded (03:30)" : data.launchd.state}`}
                >
                  <span className={`sv-quiet-chip ${readyTierCount === data.fourTierStack.length && data.fourTierStack.length > 0 ? "is-jade" : "is-brass"} num`}>
                    {readyTierCount}/{data.fourTierStack.length} capture tiers ready
                  </span>
                </Tip>
                {data.contextMode && (
                  <Tip
                    title={`Context Mode v${data.contextMode.version} (${data.contextMode.enabled ? "default on" : "paused"})`}
                    detail={`${data.contextMode.activeAgentCount}/${data.contextMode.totalAgents} CLIs wired (${data.contextMode.activeAgents.join(", ")}). ${
                      data.contextMode.stats.bytesSaved > 0
                        ? `${fmtBytes(data.contextMode.stats.bytesSaved)} kept out of context (${data.contextMode.stats.savedPct.toFixed(1)}% saved across ${fmtNum(data.contextMode.stats.calls)} calls). `
                        : ""
                    }Zero telemetry verified=${String(data.contextMode.zeroTelemetryVerified)}. Full tool outputs backed up via macLive/contextModeDbs.`}
                  >
                    <span className={`sv-quiet-chip ${data.contextMode.enabled && data.contextMode.installed ? "is-jade" : "is-brass"} num`}>
                      Context Mode · {data.contextMode.activeAgentCount}/{data.contextMode.totalAgents}
                    </span>
                  </Tip>
                )}
                <Tip
                  title="Capture Rules"
                  detail="Counts the rules switched on in invariants.json. It does not test them. Click to read each rule."
                >
                  <button
                    type="button"
                    className={`sv-quiet-chip ${allInvariantsOn ? "is-jade" : "is-red"} num`}
                    onClick={() => {
                      setLedgerProviderFilter(null);
                      setLedgerModalOpen(true);
                    }}
                  >
                    {data.invariants.enabledCount}/{data.invariants.totalCount} rules on
                  </button>
                </Tip>
              </div>
            </div>

            {/* 3 Hero SohneNum Totals (NO border-left dividers!) */}
            <div className="vi-totals">
              <div className="vi-total-item">
                <div className="vi-total-num num">
                  {meta ? fmtNum(meta.counts.sessions) : "0"}
                </div>
                <p>Product / session pairs</p>
              </div>
              <div className="vi-total-item">
                <div className="vi-total-num num">
                  {meta ? fmtNum(meta.counts.events) : "0"}
                </div>
                <p>Indexed warehouse events</p>
              </div>
              <div className="vi-total-item">
                <div className="vi-total-num num">
                  {fmtNum(data.rescueArchive.totalFiles)}
                </div>
                <p>Locked 0444 rescue files</p>
              </div>
            </div>

            {/* Thin Horizontal Distribution Bar */}
            <div className="vi-dist-bar" aria-hidden="true">
              <span style={{ width: `${distShares.primary.pct}%` }} />
              <span style={{ width: `${distShares.secondary.pct}%` }} />
              <span style={{ width: `${distShares.rest.pct}%` }} />
            </div>

            <div className="vi-dist-key num">
              <span>
                <i className="vi-key-dot is-jade" />
                {distShares.primary.label}
              </span>
              <span>
                <i className="vi-key-dot is-brass" />
                {distShares.secondary.label}
              </span>
              <span>
                <i className="vi-key-dot is-slate" />
                {distShares.rest.label} · {fmtBytes(data.rescueArchive.totalBytes)} rescued · {meta ? fmtBytes(meta.dbBytes) : ""} DuckDB
              </span>
            </div>

            {/* Top Sources Table (matching mockup_04_vault_history.png) */}
            <div className="vi-sources">
              <div className="vi-source-row is-head">
                <span>Top sources</span>
                <span>Share of warehouse</span>
                <span className="vi-right">Events</span>
              </div>
              {topSources.map((src) => (
                <Tip
                  key={src.value}
                  title={src.brand.label}
                  detail={`${fmtNum(src.sessions)} sessions · ${fmtNum(src.events)} events · ${fmtNum(src.darrellPrompts)} prompts by me`}
                  accentRgb={src.brand.accentRgb}
                >
                  <div className="vi-source-row">
                    <div className="vi-source-name">
                      <ProductMascot product={src.value} size={26} />
                      <span>{src.brand.label}</span>
                    </div>
                    <div className="vi-source-bar-wrap">
                      <div className="vi-track">
                        <span style={{ width: `${src.barPct}%` }} />
                      </div>
                      <span className="num vi-share-pct">{src.sharePct.toFixed(1)}%</span>
                    </div>
                    <span className="num vi-right">{fmtNum(src.events)}</span>
                  </div>
                </Tip>
              ))}
            </div>

            {/* Quiet Retention Note */}
            <div className="vi-hint">
              <Info size={13.5} strokeWidth={1.7} />
              <span>
                Claude <span className="code-mono">cleanupPeriodDays</span>{" "}
                <span className="num">{data.claudeRetention.cleanupPeriodDays ?? "unset"}</span> (
                <span className="code-mono">showThinkingSummaries</span>{" "}
                {String(data.claudeRetention.showThinkingSummaries)}) · Codex{" "}
                <span className="code-mono">model_reasoning_summary</span>{" "}
                <span className="code-mono">{data.codexConfig.modelReasoningSummary || "unset"}</span> ·
                Daily capture <span className="num">03:30</span> (
                {data.launchd.loaded ? "loaded" : data.launchd.state}).
              </span>
            </div>

            {/* Compact 4-Tier Capture Strip (T1-T4, full detail on <Tip> hover) */}
            <div className="vi-tier-strip">
              {data.fourTierStack.map((tier) => {
                const ok =
                  tier.status === "active" ||
                  tier.status === "verified" ||
                  tier.status === "configured";
                const tierDetail =
                  tier.tier === "T2"
                    ? `${tier.detail} (Claude showThinkingSummaries & Codex model_reasoning_summary)`
                    : tier.detail;
                return (
                  <Tip
                    key={tier.tier}
                    title={`${tier.tier} · ${tier.name}`}
                    detail={tierDetail}
                    meta={tier.endpoint ? `${tier.endpoint} · status: ${tier.status}` : `status: ${tier.status}`}
                  >
                    <div className="vi-tier-box">
                      <div className="vi-tier-name">
                        <span className={`sv-inline-dot ${ok ? "is-jade" : "is-brass"}`} />
                        <span className="num">{tier.tier}</span>
                        <span>
                          {tier.tier === "T1"
                            ? "Pass-through"
                            : tier.tier === "T2"
                            ? "Stream + CoT"
                            : tier.tier === "T3"
                            ? "Byte-offset"
                            : "Raw blobs"}
                        </span>
                      </div>
                      <span className="vi-tier-sub">
                        {tier.tier === "T1"
                          ? "127.0.0.1 · TLS intact"
                          : tier.tier === "T2"
                          ? "showThinking · detailed"
                          : tier.tier === "T3"
                          ? "launchd 03:30 · .zst"
                          : "100% verbatim · 0444"}
                      </span>
                    </div>
                  </Tip>
                );
              })}
            </div>
          </section>

          {/* RIGHT COLUMN: Teamup Replay Quick-List + Capture Rules + Vault Lock & Restore Proof */}
          <div className="vi-side-col">
            {/* Card 1: Teamup Replay Quick-List + Usage Ledger Inset */}
            <section className="sv-panel vi-archive" aria-label="Teamup replay quick list">
              <div className="sv-phead-bare">
                <div>
                  <h2 className="sv-panel-title">Teamup replay</h2>
                  <p className="vi-archive-sub num">
                    {fpReplay
                      ? `${fpReplay.launchCount} First Proof launches · ${fpReplay.distinctProviderSessions.length} sessions · ${fpReplay.eventLineCount} events`
                      : `${fmtNum(teamups.length)} discovered Teamup roots`}
                  </p>
                </div>
                {teamups.some((root) => root.rootId === "first-proof-20261211") && (
                  <Tip title="Open Dec 11 First Proof" detail="Jump directly into the First Proof Supervision Room">
                    <button
                      type="button"
                      className="sv-quiet-chip is-red"
                      onClick={() => onOpenTeamup("first-proof-20261211")}
                    >
                      <span>Dec 11 · First Proof</span>
                    </button>
                  </Tip>
                )}
              </div>

              <div className="vi-replay-list">
                {quickReplayRoots.map((root) => (
                  <button
                    key={root.rootId}
                    type="button"
                    className={`vi-replay-row ${root.isFirstProof ? "is-featured" : ""}`}
                    onClick={() => onOpenTeamup(root.rootId)}
                  >
                    <ProductMascot product={root.providers[0] || "codex"} size={28} />
                    <div className="vi-replay-copy">
                      <strong>{root.label}</strong>
                      <span className="code-mono">
                        {root.repoName} · <span className="num">{root.launchCount}L · {root.providerSessionCount}S</span>
                      </span>
                    </div>
                    <span className="vi-replay-status">
                      <span
                        className={`sv-inline-dot ${
                          root.timeoutCount > 0 ? "is-brass" : "is-jade"
                        }`}
                      />
                      <span className="num">
                        {root.timeoutCount > 0
                          ? `${root.timeoutCount} timeout`
                          : `${root.completedCount} done`}
                      </span>
                    </span>
                  </button>
                ))}
              </div>

              {/* Clean Usage Ledger Inset (matching mockup_04_vault_history.png) */}
              {activeFpBill && (
                <div className="vi-usage-inset">
                  <div className="sv-phead-bare">
                    <div>
                      <span className="vi-usage-title">Usage ledger</span>
                      <span className="vi-usage-sub">
                        {activeFpBill.costScope === "session_cumulative_reported"
                          ? "Resumed cumulative · USD"
                          : "Reported cost · USD"}
                      </span>
                    </div>
                    <div className="vi-usage-right">
                      <span className="vi-usage-cost num">{fmtUsd(activeFpBill.costUsd)}</span>
                      {fpBills.length > 1 && (
                        <div className="vi-bill-dots">
                          {fpBills.map((b, idx) => (
                            <Tip
                              key={b.launchId}
                              title={b.launchName.replace(/^\d{8}-\d{6}-\d+-/, "")}
                              detail={`${fmtUsd(b.costUsd)} · ${b.dedupedDuplicateReports} dup collapsed`}
                            >
                              <button
                                type="button"
                                className={`vi-bill-dot ${selectedBillingIdx === idx ? "is-active" : ""}`}
                                onClick={() => setSelectedBillingIdx(idx)}
                                aria-label={`Inspect launch ${idx + 1} billing`}
                              />
                            </Tip>
                          ))}
                        </div>
                      )}
                    </div>
                  </div>
                  <dl className="sv-usage-dl num">
                    <div>
                      <dt>Input</dt>
                      <dd>{fmtNum(activeFpBill.inputTokens)}</dd>
                    </div>
                    <div>
                      <dt>Output</dt>
                      <dd>{fmtNum(activeFpBill.outputTokens)}</dd>
                    </div>
                    <div>
                      <dt>Cache read</dt>
                      <dd>{fmtNum(activeFpBill.cacheReadTokens)}</dd>
                    </div>
                    <div>
                      <dt>Cache write</dt>
                      <dd>{fmtNum(activeFpBill.cacheWriteTokens)}</dd>
                    </div>
                  </dl>
                  <div className="sv-usage-note">
                    {activeFpBill.dedupedDuplicateReports > 0
                      ? `${activeFpBill.dedupedDuplicateReports} matching cost report collapsed · counted once.`
                      : "Verified per-launch billing report."}
                  </div>
                </div>
              )}
            </section>

            {/* Card 2: Capture Rules (compact quiet card matching mockup_04_vault_history.png) */}
            <section className="sv-panel vi-guard" aria-label="Capture Rules">
              <div className="sv-phead-bare">
                <div className="sv-phead-left">
                  <ShieldCheck size={16} strokeWidth={1.75} />
                  <h2 className="sv-panel-title">Capture Rules</h2>
                </div>
                <div className="sv-phead-right">
                  <span className={`sv-quiet-chip ${allInvariantsOn ? "is-jade" : "is-red"} num`}>
                    {data.invariants.enabledCount}/{data.invariants.totalCount} rules on
                  </span>
                  <button
                    type="button"
                    className="sv-text-link"
                    onClick={() => {
                      setLedgerProviderFilter(null);
                      setLedgerModalOpen(true);
                    }}
                  >
                    <span>Ledger</span>
                    <ChevronRight size={13.5} />
                  </button>
                </div>
              </div>

              <div className="vi-guard-grid">
                {data.ledger.byProvider.map((pa) => {
                  const hasCuts = pa.caughtCutsCount > 0;
                  return (
                    <Tip
                      key={pa.provider}
                      title={`${pa.label}${pa.latestModel ? ` · ${pa.latestModel}` : ""}`}
                      detail={
                        hasCuts
                          ? `${pa.caughtCutsCount} changes flagged for review (${(pa.latestResolution || "logged").replace(/_/g, " ")}) · Click to inspect ledger`
                          : "No changes flagged"
                      }
                      meta={pa.latestSessionId ? `session ${maskDisplay(pa.latestSessionId, cameraSafe, "sid")}` : undefined}
                    >
                      <button
                        type="button"
                        className={`vi-guard-cell ${hasCuts ? "is-alert" : ""}`}
                        onClick={() => {
                          setLedgerProviderFilter(pa.provider);
                          setLedgerModalOpen(true);
                        }}
                      >
                        <div className="vi-guard-prov">
                          <span className={`sv-inline-dot ${hasCuts ? "is-brass" : "is-jade"}`} />
                          <span>
                            {pa.label}
                            {pa.latestModel ? ` · ${pa.latestModel.replace("gpt-", "")}` : ""}
                          </span>
                        </div>
                        <div className={`vi-guard-val num ${hasCuts ? "is-brass" : "is-jade"}`}>
                          {hasCuts
                            ? `${pa.caughtCutsCount} ${pa.caughtCutsCount === 1 ? "change" : "changes"} flagged`
                            : "0 flagged"}
                        </div>
                      </button>
                    </Tip>
                  );
                })}
              </div>

              <div className="vi-guard-foot">
                {(() => {
                  const tiers = data.fourTierStack || [];
                  const attentionTiers = tiers.length - readyTierCount;
                  const allTiersReady = tiers.length > 0 && attentionTiers === 0;
                  const restoreStamp = data.restoreDrill.verifiedAtUtc
                    ? compactDate(data.restoreDrill.verifiedAtUtc)
                    : null;
                  return (
                    <>
                      <span>
                        <span className={`sv-inline-dot ${allTiersReady ? "is-jade" : "is-brass"}`} />{" "}
                        Live tiers: {readyTierCount}/{tiers.length} ready
                        {attentionTiers > 0 ? ` (${attentionTiers} attention/idle)` : ""}
                        {restoreStamp ? ` · Restore check ${restoreStamp}` : ""}
                      </span>
                      <span className="code-mono">
                        invariants.json ({data.invariants.enabledCount}/{data.invariants.totalCount})
                      </span>
                    </>
                  );
                })()}
              </div>
            </section>

            {/* Card 3: Vault Lock & Restore Proof (compact 2-row glass card) */}
            <section className="sv-panel vi-protect" aria-label="Vault lock and restore proof">
              <Tip
                title="Phase 0 Write-Once Rescue Lock"
                detail={`${fmtNum(data.rescueArchive.totalFiles)} read-only 0444 files (${fmtBytes(data.rescueArchive.totalBytes)}) · ${fmtNum(data.rescueArchive.sqliteBackupsVerified)} SQLite backups`}
                meta={maskDisplay(data.rescueArchive.manifestPath, cameraSafe, "rescue")}
              >
                <button
                  type="button"
                  className="vi-protect-row"
                  onClick={() => setRestoreModalOpen(true)}
                >
                  <span className="vi-protect-left">
                    <Lock size={14} strokeWidth={1.7} />
                    <span>Write-once lock</span>
                  </span>
                  <span className="vi-protect-right num">
                    <span
                      className={`sv-inline-dot ${
                        data.rescueArchive.manifestLocked0444 ? "is-jade" : "is-brass"
                      }`}
                    />
                    <span>
                      {data.rescueArchive.manifestLocked0444
                        ? `0444 Locked · ${fmtNum(data.rescueArchive.totalFiles)} files`
                        : "Unlocked"}
                    </span>
                  </span>
                </button>
              </Tip>

              <Tip
                title="Isolated Restore Verification Drill"
                detail={
                  data.restoreDrill.ok
                    ? `${fmtNum(data.restoreDrill.sha256VerifiedCount)}/${fmtNum(data.restoreDrill.restoredFileCount)} SHA-256 verified (${fmtBytes(data.restoreDrill.restoredBytes)}), ${fmtNum(data.restoreDrill.sqliteIntegrityPassed)}/${fmtNum(data.restoreDrill.sqliteTotalExpected)} SQLite PRAGMA integrity_check ok`
                    : "Run verifyRestoreDrill.py to generate restore proof"
                }
                meta={data.restoreDrill.verifiedAtUtc ? fmtTs(data.restoreDrill.verifiedAtUtc) : undefined}
              >
                <button
                  type="button"
                  className="vi-protect-row"
                  onClick={() => setRestoreModalOpen(true)}
                >
                  <span className="vi-protect-left">
                    <Database size={14} strokeWidth={1.7} />
                    <span>Backup and restore</span>
                  </span>
                  <span className="vi-protect-right num">
                    <span
                      className={`sv-inline-dot ${data.restoreDrill.ok ? "is-jade" : "is-brass"}`}
                    />
                    <span>
                      {data.restoreDrill.ok
                        ? `Verified · ${fmtNum(data.restoreDrill.sqliteIntegrityPassed)}/${fmtNum(data.restoreDrill.sqliteTotalExpected)} SQLite`
                        : "Unverified"}
                    </span>
                    <ChevronRight size={13.5} />
                  </span>
                </button>
              </Tip>
            </section>
          </div>
        </div>
      )}

      {/* Modal 1: Integrity Ledger & 6/6 Capture Rules */}
      <AnimatePresence>
        {ledgerModalOpen && data && (
          <motion.div
            className="tf-modal-backdrop"
            onClick={() => setLedgerModalOpen(false)}
            role="dialog"
            aria-modal="true"
            aria-label="Integrity Ledger and Capture Rules"
            initial={{ opacity: 0 }}
            animate={{ opacity: 1 }}
            exit={{ opacity: 0 }}
            transition={{ duration: 0.16 }}
          >
            <motion.div
              className="tf-modal-sheet sv-modal"
              onClick={(e) => e.stopPropagation()}
              initial={{ opacity: 0, transform: "scale(0.96) translateY(8px)" }}
              animate={{ opacity: 1, transform: "scale(1) translateY(0px)" }}
              exit={{ opacity: 0, transform: "scale(0.96) translateY(8px)" }}
              transition={{ duration: 0.18, ease: [0.23, 1, 0.32, 1] }}
            >
              <div className="tf-modal-head">
                <div className="sv-phead-left">
                  <ShieldCheck size={16} style={{ color: "var(--tf-jade)" }} />
                  <span className="sheet-heading">Integrity Ledger &amp; Capture Rules</span>
                  <span className="sv-quiet-chip is-jade num">
                    {data.invariants.enabledCount}/{data.invariants.totalCount} active
                  </span>
                </div>
                <button
                  type="button"
                  className="tf-icon-btn sm"
                  onClick={() => setLedgerModalOpen(false)}
                  aria-label="Close integrity ledger modal"
                >
                  <X size={15} />
                </button>
              </div>

              <div className="tf-modal-body">
                <div className="vi-modal-section">
                  <div className="sv-phead-bare">
                    <span className="sv-meta-k">modelIntegrityLedger.jsonl</span>
                    {ledgerProviderFilter && (
                      <button
                        type="button"
                        className="sv-text-link"
                        onClick={() => setLedgerProviderFilter(null)}
                      >
                        Show all providers
                      </button>
                    )}
                  </div>

                  {filteredLedgerEntries.length === 0 ? (
                    <div className="sv-empty-quiet">No alerts logged for this provider.</div>
                  ) : (
                    filteredLedgerEntries.map((entry: IntegrityLedgerEntry) => (
                      <div key={entry.entry_id} className="vi-ledger-card">
                        <div className="sv-phead-bare">
                          <div className="sv-phead-left">
                            <ProductMascot product={entry.provider} size={20} />
                            <strong className="code-mono">{entry.model}</strong>
                            <span className="sv-quiet-chip is-brass num">
                              {entry.caught_cuts_count ?? (entry.caught_cuts || []).length} changes flagged
                            </span>
                            <span className="sv-quiet-chip is-jade">
                              {(entry.owner_reversal_status || "logged").replace(/_/g, " ")}
                            </span>
                          </div>
                          <span className="num sv-meta-k">{fmtTs(entry.timestamp_utc)}</span>
                        </div>

                        <div className="code-mono sv-proof-cwd">
                          session: {maskDisplay(entry.session_id, cameraSafe, "session")}
                        </div>

                        {(entry.caught_cuts || []).map((c, idx) => (
                          <div key={`${c.invariant_id}-${idx}`} className="vi-cut-item">
                            <div className="sv-phead-left">
                              <span className="sv-quiet-chip is-red num">{c.invariant_id}</span>
                              <span className="code-mono">{c.action}</span>
                            </div>
                            <p>{c.summary}</p>
                          </div>
                        ))}
                      </div>
                    ))
                  )}
                </div>

                <div className="vi-modal-section">
                  <span className="sv-meta-k">
                    Protected Invariants ({data.invariants.policyOwner || "No owner set"} ·{" "}
                    {data.invariants.protectedPathsCount} protected paths)
                  </span>
                  <div className="vi-inv-grid">
                    {data.invariants.items.map((inv) => (
                      <div key={inv.id} className="vi-inv-row">
                        <div className="sv-phead-bare">
                          <span className="code-mono">
                            <strong>{inv.id}</strong> · {inv.title || inv.name}
                          </span>
                          <CheckCircle2
                            size={14}
                            style={{ color: inv.enabled ? "var(--tf-jade)" : "var(--tf-red)" }}
                          />
                        </div>
                        {(inv.summary || inv.description) && <p>{inv.summary || inv.description}</p>}
                      </div>
                    ))}
                  </div>
                </div>
              </div>
            </motion.div>
          </motion.div>
        )}
      </AnimatePresence>

      {/* Modal 2: Vault Lock & Isolated Restore Proof */}
      <AnimatePresence>
        {restoreModalOpen && data && (
          <motion.div
            className="tf-modal-backdrop"
            onClick={() => setRestoreModalOpen(false)}
            role="dialog"
            aria-modal="true"
            aria-label="Vault lock and restore proof"
            initial={{ opacity: 0 }}
            animate={{ opacity: 1 }}
            exit={{ opacity: 0 }}
            transition={{ duration: 0.16 }}
          >
            <motion.div
              className="tf-modal-sheet sv-modal"
              onClick={(e) => e.stopPropagation()}
              initial={{ opacity: 0, transform: "scale(0.96) translateY(8px)" }}
              animate={{ opacity: 1, transform: "scale(1) translateY(0px)" }}
              exit={{ opacity: 0, transform: "scale(0.96) translateY(8px)" }}
              transition={{ duration: 0.18, ease: [0.23, 1, 0.32, 1] }}
            >
              <div className="tf-modal-head">
                <div className="sv-phead-left">
                  <Lock size={16} style={{ color: "var(--tf-jade)" }} />
                  <span className="sheet-heading">Vault Lock &amp; Restore Proof</span>
                  <span className={`sv-quiet-chip ${data.restoreDrill.ok ? "is-jade" : "is-brass"}`}>
                    {data.restoreDrill.ok ? "Verified · Passed" : "Unverified"}
                  </span>
                </div>
                <button
                  type="button"
                  className="tf-icon-btn sm"
                  onClick={() => setRestoreModalOpen(false)}
                  aria-label="Close restore proof modal"
                >
                  <X size={15} />
                </button>
              </div>

              <div className="tf-modal-body">
                <div className="sv-proof-meta">
                  <div>
                    <span className="sv-meta-k">Phase 0 Rescue Lock</span>
                    <span className="sv-meta-v num">
                      {fmtNum(data.rescueArchive.totalFiles)} files ·{" "}
                      {fmtBytes(data.rescueArchive.totalBytes)} (0444)
                    </span>
                  </div>
                  <div>
                    <span className="sv-meta-k">SHA-256 Verification</span>
                    <span className="sv-meta-v num">
                      {fmtNum(data.restoreDrill.sha256VerifiedCount)} /{" "}
                      {fmtNum(data.restoreDrill.restoredFileCount)} matched (
                      {fmtNum(data.restoreDrill.sha256MismatchCount)} mismatches)
                    </span>
                  </div>
                  <div>
                    <span className="sv-meta-k">SQLite Integrity</span>
                    <span className="sv-meta-v num">
                      {fmtNum(data.restoreDrill.sqliteIntegrityPassed)} /{" "}
                      {fmtNum(data.restoreDrill.sqliteTotalExpected)} PRAGMA integrity_check ok
                    </span>
                  </div>
                  <div>
                    <span className="sv-meta-k">Verified Timestamp</span>
                    <span className="sv-meta-v num">
                      {fmtTs(data.restoreDrill.verifiedAtUtc)}
                      {data.restoreDrill.durationSeconds != null
                        ? ` (${data.restoreDrill.durationSeconds.toFixed(2)}s)`
                        : ""}
                    </span>
                  </div>
                </div>

                <div className="vi-modal-section">
                  <span className="sv-meta-k">Rescue Archive Categories</span>
                  <div className="vi-cat-compact">
                    {sortedCategories.map((c) => (
                      <div key={c.name} className="vi-cat-line">
                        <span>{formatCategoryName(c.name)}</span>
                        <span className="num">
                          {fmtNum(c.files)} files · {fmtBytes(c.bytes)}
                        </span>
                      </div>
                    ))}
                  </div>
                </div>

                <div className="sv-proof-safety">
                  <CheckCircle2 size={14} />
                  <span>
                    Temp directory cleaned: {data.restoreDrill.tempDirCleaned ? "Yes" : "No"} ·{" "}
                    <span className="code-mono">
                      {maskDisplay(data.restoreDrill.path, cameraSafe, "curated")}
                    </span>
                  </span>
                </div>
              </div>
            </motion.div>
          </motion.div>
        )}
      </AnimatePresence>
    </div>
  );
};
