import React, { useCallback, useEffect, useMemo, useState } from "react";
import { Check, Copy, KeyRound, PackageCheck, RefreshCw, Rocket, ShieldCheck } from "lucide-react";
import { fetchRlvrOverview, postRlvrPackage, postRlvrStage } from "../api";
import type { RlvrOverviewResponse } from "../types";
import { compactDate, fmtNum } from "./Stamps";

interface Props {
  onStatusNotice: (notice: { ok: boolean; msg: string }) => void;
}

type ContractMode = "guided" | "builder" | "researcher";
type Backend = "tinker" | "prime_intellect" | "fireworks";

const MODES: ReadonlyArray<readonly [ContractMode, string]> = [
  ["guided", "Guided"],
  ["builder", "Builder"],
  ["researcher", "Researcher"],
];

const DEFAULT_MODEL_BY_BACKEND: Record<Backend, string> = {
  tinker: "Qwen/Qwen4-35B-A3B",
  prime_intellect: "Qwen/Qwen4-35B-A3B",
  fireworks: "accounts/fireworks/models/qwen3p8-27b",
};

const StepMetricChart: React.FC<{
  points: RlvrOverviewResponse["rlvrCurves"][number]["points"];
}> = ({ points }) => {
  if (points.length === 0) return null;
  const maxReward = Math.max(0.25, ...points.map((p) => Math.abs(p.meanReward ?? 0)));
  const maxRam = Math.max(1, ...points.map((p) => p.peakMemGb ?? 0));
  const last = points[points.length - 1];

  return (
    <div className="trn-rlvr-viz">
      <div className="trn-rlvr-viz-kpis">
        <div className="trn-rlvr-mini-stat">
          <span>Steps</span>
          <strong className="num">{fmtNum(points.length)}</strong>
        </div>
        <div className="trn-rlvr-mini-stat">
          <span>Latest reward</span>
          <strong className="num">{last.meanReward != null ? last.meanReward.toFixed(3) : "Unknown"}</strong>
        </div>
        <div className="trn-rlvr-mini-stat">
          <span>Bench pass</span>
          <strong className="num">
            {last.meanBenchmarkPass != null ? `${(last.meanBenchmarkPass * 100).toFixed(1)}%` : "Unknown"}
          </strong>
        </div>
        <div className="trn-rlvr-mini-stat">
          <span>Peak RAM</span>
          <strong className="num">{maxRam > 0 ? `${maxRam.toFixed(1)} GB` : "Unknown"}</strong>
        </div>
      </div>

      <div className="trn-rlvr-bars" aria-label="Reward by step">
        {points.map((pt, idx) => {
          const r = pt.meanReward ?? 0;
          const pct = Math.min(100, Math.max(6, Math.round((Math.abs(r) / maxReward) * 100)));
          return (
            <div key={idx} className="trn-rlvr-bar-col">
              <div className="trn-rlvr-bar-track">
                <span
                  className={`trn-rlvr-bar-fill ${r > 0 ? "is-jade" : r < 0 ? "is-crimson" : "is-idle"}`}
                  style={{ height: `${pct}%` }}
                />
              </div>
              <span className="trn-rlvr-bar-lbl mono">s{pt.step ?? idx + 1}</span>
            </div>
          );
        })}
      </div>
    </div>
  );
};

export const RlvrStudioTab: React.FC<Props> = ({ onStatusNotice }) => {
  const [data, setData] = useState<RlvrOverviewResponse | null>(null);
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [busy, setBusy] = useState<string | null>(null);
  const [copiedId, setCopiedId] = useState<string | null>(null);

  // Unified experiment contract: Guided -> Builder -> Researcher
  const [contractMode, setContractMode] = useState<ContractMode>("guided");
  const [question, setQuestion] = useState(
    "Does 50-step cloudSafe RLVR on Qwen4-35B-A3B beat the memory-only baseline on verifiable tasks with >=90% general retention?"
  );
  const [backend, setBackend] = useState<Backend>("tinker");
  const [baseModel, setBaseModel] = useState("Qwen/Qwen4-35B-A3B");
  const [budgetCapUsd, setBudgetCapUsd] = useState("25.00");
  const [steps, setSteps] = useState("50");
  const [loraRank, setLoraRank] = useState("32");
  const [harness, setHarness] = useState("covenant-stepdown-pair");
  const [retentionPolicy, setRetentionPolicy] = useState<"zero_data_retention" | "ephemeral_job_only">(
    "zero_data_retention"
  );
  const [scorer, setScorer] = useState("check_rules");
  const [seed, setSeed] = useState("42");
  const [learningRate, setLearningRate] = useState("0.0002");
  const [selectedPkgId, setSelectedPkgId] = useState("");

  const load = useCallback(
    async (signal?: AbortSignal) => {
      setLoading(true);
      setLoadError(null);
      try {
        const res = await fetchRlvrOverview(signal);
        setData(res);
        if (res.packages.length > 0) {
          setSelectedPkgId((cur) => cur || res.packages[0].packageId);
        }
      } catch (e) {
        if ((e as Error).name !== "AbortError") {
          setLoadError(String(e));
          onStatusNotice({ ok: false, msg: String(e) });
        }
      } finally {
        if (!signal?.aborted) setLoading(false);
      }
    },
    [onStatusNotice]
  );

  useEffect(() => {
    const ac = new AbortController();
    void load(ac.signal);
    return () => ac.abort();
  }, [load]);

  const activeBackendMeta = useMemo(
    () => data?.backends.find((b) => b.id === backend) || null,
    [data, backend]
  );

  const recommendedModels = useMemo(() => {
    if (activeBackendMeta?.recommendedModels && activeBackendMeta.recommendedModels.length > 0) {
      return activeBackendMeta.recommendedModels;
    }
    return [DEFAULT_MODEL_BY_BACKEND[backend]];
  }, [activeBackendMeta, backend]);

  const handleBackendChange = (next: Backend) => {
    setBackend(next);
    const matched = data?.backends.find((b) => b.id === next);
    if (matched?.defaultModel) {
      setBaseModel(matched.defaultModel);
    } else {
      setBaseModel(DEFAULT_MODEL_BY_BACKEND[next]);
    }
    if (matched?.retention === "ephemeral_job_only" || matched?.retention === "zero_data_retention") {
      setRetentionPolicy(matched.retention);
    }
  };

  const contractPreview = useMemo(
    () => ({
      contractVersion: "1.0",
      mode: contractMode,
      question,
      datasetVersion: "benchmarkV1/cloudSafe",
      split: "chronological_v1",
      baseModel,
      backend,
      harness,
      allowedTools: [],
      scorer,
      budgetCapUsd: Number(budgetCapUsd) || 25,
      steps: Number(steps) || 50,
      loraRank: Number(loraRank) || 32,
      learningRate: Number(learningRate) || 0.0002,
      seed: Number(seed) || 42,
      retentionPolicy,
      dataClass: "cloudSafe",
      expectedOutputs: ["houseStyleAllPass", "gsm8k>=0.90", "zeroSecretLeaks"],
    }),
    [
      backend,
      baseModel,
      budgetCapUsd,
      contractMode,
      harness,
      learningRate,
      loraRank,
      question,
      retentionPolicy,
      scorer,
      seed,
      steps,
    ]
  );

  const handleBuildPackage = async () => {
    setBusy("pkg");
    try {
      const res = await postRlvrPackage();
      if (res.ok && res.manifest) {
        onStatusNotice({
          ok: true,
          msg: `Built cloudSafe package ${res.manifest.packageId} (${fmtNum(
            res.manifest.totalWritten
          )} clean rows, splitSetSha256 ${String(res.manifest.splitSetSha256).slice(0, 12)}).`,
        });
        setSelectedPkgId(String(res.manifest.packageId));
        await load();
      } else {
        onStatusNotice({ ok: false, msg: res.error || "The cloudSafe package build failed." });
      }
    } catch (e) {
      onStatusNotice({ ok: false, msg: String(e) });
    } finally {
      setBusy(null);
    }
  };

  const handleStageRun = async (verifyAndConsume: boolean) => {
    setBusy(verifyAndConsume ? "stage-verify" : "stage");
    try {
      const res = await postRlvrStage({
        contract: contractPreview,
        packageId: selectedPkgId || undefined,
        verifyAndConsume,
      });
      if (res.ok) {
        onStatusNotice({
          ok: true,
          msg: `Staged ${res.runId} (${res.status}) with Ed25519 capability ${
            res.capability?.capabilityId || ""
          }. Dispatch it with the CLI command on its row.`,
        });
        await load();
      } else {
        onStatusNotice({ ok: false, msg: res.error || "Staging failed." });
      }
    } catch (e) {
      onStatusNotice({ ok: false, msg: String(e) });
    } finally {
      setBusy(null);
    }
  };

  const handleCopy = (id: string, text: string) => {
    void navigator.clipboard?.writeText(text);
    setCopiedId(id);
    window.setTimeout(() => setCopiedId((c) => (c === id ? null : c)), 1800);
  };

  if (loading && !data) {
    return <div className="tf-note">Loading Cloud RLVR</div>;
  }

  if (!data) {
    return (
      <div className="tf-note is-error" role="alert">
        {loadError || "Cloud RLVR data is unavailable."}{" "}
        <button type="button" className="tf-link" onClick={() => void load()}>
          Retry
        </button>
      </div>
    );
  }

  const selectedPkg = data.packages.find((p) => p.packageId === selectedPkgId) || null;

  return (
    <div className="trn-stack">
      {/* Top signed-dispatch security & readiness summary */}
      <div className="trn-kpi-grid is-four">
        <div className="trn-kpi-card">
          <div className="trn-kpi-k">Ed25519 Signing Key</div>
          <div className="trn-kpi-v mono is-sm">{data.ed25519KeyFingerprint || "Unknown"}</div>
          <p className="trn-kpi-sub">Single-use capability signatures</p>
        </div>
        <div className="trn-kpi-card">
          <div className="trn-kpi-k">Tombstone Gate</div>
          <div className="trn-kpi-v is-sm">
            <span className="trn-state-lg">
              <span
                className={`tf-dot ${data.tombstonesOutboundReady ? "is-jade" : "is-crimson"}`}
                aria-hidden="true"
              />
              {data.tombstonesOutboundReady ? "Synced & Ready" : "Blocked"}
            </span>
          </div>
          <p className="trn-kpi-sub">Fail-closed outbound lineage check</p>
        </div>
        <div className="trn-kpi-card">
          <div className="trn-kpi-k">Active Package</div>
          <div className="trn-kpi-v mono is-sm">
            {selectedPkg ? selectedPkg.packageId.slice(0, 18) : "None built"}
          </div>
          <p className="trn-kpi-sub">
            {selectedPkg
              ? `${fmtNum(selectedPkg.totalWritten)} clean rows · ${
                  selectedPkg.outboundCertified ? "certified" : "uncertified"
                }`
              : "Build a certified clean-room split"}
          </p>
        </div>
        <div className="trn-kpi-card">
          <div className="trn-kpi-k">Approved Backends</div>
          <div className="trn-kpi-v num is-sm">{fmtNum(data.backends.length)} ZDR / Hosted</div>
          <p className="trn-kpi-sub">
            {fmtNum(data.stagedRuns.length)} staged runs · {fmtNum(data.capabilities.length)} capabilities
          </p>
        </div>
      </div>

      <div className="trn-two">
        {/* Left column: Experiment Contract + Recorded RLVR Step Telemetry */}
        <div className="trn-col-stack">
          <section className="trn-card" aria-label="Experiment contract">
            <div className="trn-card-head">
              <div>
                <h2>Experiment Contract</h2>
                <p className="trn-card-sub">
                  Single-use Ed25519 signed bundle for zero-data-retention cloud RLVR and distillation runs.
                </p>
              </div>
              <div className="trn-seg" role="group" aria-label="Contract detail level">
                {MODES.map(([id, lbl]) => (
                  <button
                    key={id}
                    type="button"
                    aria-pressed={contractMode === id}
                    onClick={() => setContractMode(id)}
                  >
                    {lbl}
                  </button>
                ))}
              </div>
            </div>

            {/* Approved Remote Backends (INV-05) */}
            <div className="trn-backend-grid" role="radiogroup" aria-label="Remote RLVR backend">
              {data.backends.map((b) => {
                const isSelected = backend === b.id;
                return (
                  <button
                    key={b.id}
                    type="button"
                    role="radio"
                    aria-checked={isSelected}
                    className={`trn-backend-card ${isSelected ? "is-selected" : ""}`}
                    onClick={() => handleBackendChange(b.id as Backend)}
                  >
                    <div className="trn-backend-top">
                      <strong>{b.name}</strong>
                      <span className={`tf-dot ${b.sdkPresent ? "is-jade" : "is-idle"}`} aria-hidden="true" />
                    </div>
                    <div className="trn-backend-badges">
                      {b.modes.map((m) => (
                        <span key={m} className="trn-chip mono">
                          {m}
                        </span>
                      ))}
                      <span className="trn-chip is-zdr mono">
                        {b.retention === "zero_data_retention" ? "ZDR" : "Ephemeral"}
                      </span>
                    </div>
                    {b.notes && <p className="trn-backend-note">{b.notes}</p>}
                  </button>
                );
              })}
            </div>

            <div className="trn-form">
              <label className="trn-label is-wide">
                <span>Hypothesis / Question</span>
                <textarea
                  className="tf-field"
                  rows={2}
                  value={question}
                  onChange={(e) => setQuestion(e.target.value)}
                />
              </label>

              <div className="trn-label is-wide">
                <span>Base model</span>
                <div className="trn-model-picker">
                  <input
                    aria-label="Base model"
                    className="tf-field mono"
                    value={baseModel}
                    onChange={(e) => setBaseModel(e.target.value)}
                  />
                  <div className="trn-quick-chips">
                    {recommendedModels.map((m) => (
                      <button
                        key={m}
                        type="button"
                        className={`trn-quick-chip mono ${baseModel === m ? "is-active" : ""}`}
                        onClick={() => setBaseModel(m)}
                      >
                        {m.split("/").pop() || m}
                      </button>
                    ))}
                  </div>
                </div>
              </div>

              <label className="trn-label">
                <span>Spend ceiling (USD)</span>
                <input
                  className="tf-field num"
                  type="number"
                  min="1"
                  max="500"
                  step="0.5"
                  value={budgetCapUsd}
                  onChange={(e) => setBudgetCapUsd(e.target.value)}
                />
              </label>

              <label className="trn-label">
                <span>Data class</span>
                <input className="tf-field mono" value="cloudSafe" readOnly />
              </label>

              <label className="trn-label">
                <span>Retention policy</span>
                <select
                  className="tf-field mono"
                  value={retentionPolicy}
                  onChange={(e) =>
                    setRetentionPolicy(e.target.value as "zero_data_retention" | "ephemeral_job_only")
                  }
                >
                  <option value="zero_data_retention">zero_data_retention</option>
                  <option value="ephemeral_job_only">ephemeral_job_only</option>
                </select>
              </label>

              {contractMode !== "guided" && (
                <>
                  <label className="trn-label">
                    <span>RLVR steps (1 to 200)</span>
                    <input
                      className="tf-field num"
                      type="number"
                      min="1"
                      max="200"
                      value={steps}
                      onChange={(e) => setSteps(e.target.value)}
                    />
                  </label>

                  <label className="trn-label">
                    <span>LoRA rank</span>
                    <select className="tf-field num" value={loraRank} onChange={(e) => setLoraRank(e.target.value)}>
                      <option value="8">8</option>
                      <option value="16">16</option>
                      <option value="32">32</option>
                    </select>
                  </label>

                  <label className="trn-label">
                    <span>Verifier harness</span>
                    <select className="tf-field mono" value={harness} onChange={(e) => setHarness(e.target.value)}>
                      <option value="covenant-stepdown-pair">covenant-stepdown-pair</option>
                      <option value="houseStyleTask">houseStyleTask</option>
                      <option value="benchmarkV1-holdout">benchmarkV1-holdout</option>
                    </select>
                  </label>
                </>
              )}

              {contractMode === "researcher" && (
                <>
                  <label className="trn-label">
                    <span>Scorer function</span>
                    <input className="tf-field mono" value={scorer} onChange={(e) => setScorer(e.target.value)} />
                  </label>
                  <label className="trn-label">
                    <span>Learning rate</span>
                    <input
                      className="tf-field num"
                      value={learningRate}
                      onChange={(e) => setLearningRate(e.target.value)}
                    />
                  </label>
                  <label className="trn-label">
                    <span>Seed</span>
                    <input
                      className="tf-field num"
                      type="number"
                      value={seed}
                      onChange={(e) => setSeed(e.target.value)}
                    />
                  </label>
                </>
              )}
            </div>

            {contractMode === "researcher" && (
              <div className="trn-code-panel">
                <div className="trn-code-head">
                  <span className="mono">experimentContract.json</span>
                  <button
                    type="button"
                    className="tf-btn trn-btn-sm"
                    onClick={() => handleCopy("contract-json", JSON.stringify(contractPreview, null, 2))}
                  >
                    {copiedId === "contract-json" ? <Check size={12} /> : <Copy size={12} />}
                    {copiedId === "contract-json" ? "Copied" : "Copy"}
                  </button>
                </div>
                <pre className="trn-pre">{JSON.stringify(contractPreview, null, 2)}</pre>
              </div>
            )}

            <div className="trn-actions">
              <button
                type="button"
                className="tf-btn is-primary"
                disabled={busy !== null}
                onClick={() => void handleStageRun(false)}
              >
                {busy === "stage" ? <RefreshCw size={13} className="trn-spin" /> : <KeyRound size={13} />}
                Stage and sign
              </button>
              <button
                type="button"
                className="tf-btn"
                disabled={busy !== null}
                onClick={() => void handleStageRun(true)}
              >
                {busy === "stage-verify" ? <RefreshCw size={13} className="trn-spin" /> : <Rocket size={13} />}
                Verify and consume (dry run)
              </button>
            </div>
            <p className="trn-hint" style={{ marginTop: 10 }}>
              Staging signs one single-use Ed25519 capability and writes a CLI bundle. Dispatch stays an explicit CLI
              step.
            </p>
          </section>

          <section className="trn-card" aria-label="Recorded step telemetry">
            <div className="trn-card-head">
              <div>
                <h2>
                  Recorded RLVR Telemetry
                  <span className="trn-count">{fmtNum(data.rlvrCurves.length)} runs</span>
                </h2>
                <p className="trn-card-sub">Step-level reward, pass rate, KL divergence, and peak memory from metrics.jsonl.</p>
              </div>
            </div>
            {data.rlvrCurves.length === 0 ? (
              <p className="trn-hint">No RLVR step metrics recorded yet.</p>
            ) : (
              <div className="trn-subcards">
                {data.rlvrCurves.map((curve) => (
                  <div key={curve.runId} className="trn-subcard">
                    <div className="trn-row-top">
                      <div className="trn-row-meta">
                        <strong className="mono">{curve.runId}</strong>
                        <span className="trn-chip mono">{curve.model}</span>
                        {curve.rewardMode && <span className="trn-chip mono">{curve.rewardMode}</span>}
                      </div>
                      <span className="trn-chip mono">{fmtNum(curve.points.length)} steps</span>
                    </div>

                    <StepMetricChart points={curve.points} />

                    <div className="trn-tablewrap" style={{ marginTop: 10 }}>
                      <table className="tf-table">
                        <thead>
                          <tr>
                            <th>Step</th>
                            <th className="r">Mean reward</th>
                            <th className="r">Bench pass</th>
                            <th className="r">KL</th>
                            <th className="r">Loss</th>
                            <th className="r">Peak RAM</th>
                          </tr>
                        </thead>
                        <tbody>
                          {curve.points.map((pt, i) => (
                            <tr key={i}>
                              <td className="num">{pt.step ?? i + 1}</td>
                              <td className="r num">{pt.meanReward != null ? pt.meanReward.toFixed(4) : "Unknown"}</td>
                              <td className="r num">
                                {pt.meanBenchmarkPass != null
                                  ? `${(pt.meanBenchmarkPass * 100).toFixed(1)}%`
                                  : "Unknown"}
                              </td>
                              <td className="r num">{pt.kl != null ? pt.kl.toFixed(4) : "Unknown"}</td>
                              <td className="r num">{pt.loss != null ? pt.loss.toFixed(4) : "Unknown"}</td>
                              <td className="r num">
                                {pt.peakMemGb != null ? `${pt.peakMemGb.toFixed(1)} GB` : "Unknown"}
                              </td>
                            </tr>
                          ))}
                        </tbody>
                      </table>
                    </div>
                  </div>
                ))}
              </div>
            )}
          </section>
        </div>

        {/* Right column: Clean-room packages, Staged runs, Capabilities */}
        <div className="trn-col-stack">
          <section className="trn-card" aria-label="cloudSafe packages">
            <div className="trn-card-head">
              <div>
                <h2>
                  Clean-Room Packages
                  <span className="trn-count">{fmtNum(data.packages.length)}</span>
                </h2>
                <p className="trn-card-sub">SHA-256 verified splits screened for credentials, PII, and tombstones.</p>
              </div>
              <button
                type="button"
                className="tf-btn trn-btn-sm"
                disabled={busy !== null}
                onClick={() => void handleBuildPackage()}
              >
                {busy === "pkg" ? <RefreshCw size={12} className="trn-spin" /> : <PackageCheck size={12} />}
                Build package
              </button>
            </div>

            {data.packages.length === 0 ? (
              <p className="trn-hint">
                No package built yet. Building screens benchmarkV1/cloudSafe again for secrets, PII, and tombstones,
                then writes a SHA-256 manifest.
              </p>
            ) : (
              <div className="trn-subcards">
                {data.packages.map((pkg) => {
                  const dropped =
                    (pkg.dropped.secret_hit || 0) + (pkg.dropped.pii_hit || 0) + (pkg.dropped.tombstone || 0);
                  const active = selectedPkgId === pkg.packageId;
                  return (
                    <button
                      key={pkg.packageId}
                      type="button"
                      className={`trn-subcard is-interactive ${active ? "is-selected" : ""}`}
                      onClick={() => setSelectedPkgId(pkg.packageId)}
                    >
                      <div className="trn-row-top">
                        <div className="trn-row-meta">
                          <strong className="mono">{pkg.packageId}</strong>
                          <span className="trn-state">
                            <span
                              className={`tf-dot ${pkg.outboundCertified ? "is-jade" : "is-brass"}`}
                              aria-hidden="true"
                            />
                            {pkg.outboundCertified ? "Certified" : "Not certified"}
                          </span>
                          {pkg.createdAtUtc && <span className="mono">{compactDate(pkg.createdAtUtc)}</span>}
                        </div>
                        <span className="trn-chip mono">sha256:{pkg.splitSetSha256.slice(0, 10)}</span>
                      </div>
                      <p className="trn-row-sub num" style={{ textAlign: "left" }}>
                        train {fmtNum(pkg.counts.train || 0)} · valid {fmtNum(pkg.counts.valid || 0)} · test{" "}
                        {fmtNum(pkg.counts.test || 0)} · dropped {fmtNum(dropped)} · scanned{" "}
                        {fmtNum(pkg.totalScanned)}
                      </p>
                    </button>
                  );
                })}
              </div>
            )}
          </section>

          <section className="trn-card" aria-label="Staged runs">
            <div className="trn-card-head">
              <div>
                <h2>
                  Staged Runs
                  <span className="trn-count">{fmtNum(data.stagedRuns.length)}</span>
                </h2>
                <p className="trn-card-sub">Signed local bundles ready for manual CLI dispatch.</p>
              </div>
            </div>

            {data.stagedRuns.length === 0 ? (
              <p className="trn-hint">No staged runs. Stage a contract to get a signed capability and CLI bundle.</p>
            ) : (
              <div className="trn-subcards">
                {data.stagedRuns.map((run) => (
                  <div key={run.runId} className="trn-subcard">
                    <div className="trn-row-top">
                      <div className="trn-row-meta">
                        <strong className="mono">{run.runId}</strong>
                        <span className="trn-chip mono">{run.backend}</span>
                        <span className="trn-chip num">${run.budgetCapUsd.toFixed(2)} cap</span>
                        <span className="trn-state">
                          <span
                            className={`tf-dot ${
                              run.status === "verified_dispatched_dryrun" ? "is-jade" : "is-brass"
                            }`}
                            aria-hidden="true"
                          />
                          {run.status}
                        </span>
                      </div>
                      <button
                        type="button"
                        className="tf-btn trn-btn-sm"
                        onClick={() => handleCopy(run.runId, run.cliCommand)}
                      >
                        {copiedId === run.runId ? <Check size={12} /> : <Copy size={12} />}
                        {copiedId === run.runId ? "Copied" : "Copy"}
                      </button>
                    </div>
                    <code className="trn-cmd-box">{run.cliCommand}</code>
                  </div>
                ))}
              </div>
            )}
          </section>

          <section className="trn-card" aria-label="Capabilities">
            <div className="trn-card-head">
              <div>
                <h2>
                  <ShieldCheck size={14} strokeWidth={1.8} />
                  Signed Capabilities
                  <span className="trn-count">{fmtNum(data.capabilities.length)} issued</span>
                </h2>
                <p className="trn-card-sub">Atomic single-use tokens pinned to split SHA-256 digests.</p>
              </div>
            </div>
            {data.capabilities.length === 0 ? (
              <p className="trn-hint">No capabilities issued yet.</p>
            ) : (
              <div className="trn-tablewrap">
                <table className="tf-table">
                  <thead>
                    <tr>
                      <th>Capability</th>
                      <th className="r">Cap</th>
                      <th className="r">State</th>
                    </tr>
                  </thead>
                  <tbody>
                    {data.capabilities.map((c) => (
                      <tr key={c.capabilityId}>
                        <td>
                          <span className="trn-cell-main mono">
                            {c.capabilityId} · {c.destination}
                          </span>
                          <span className="trn-cell-sub">
                            sig {c.signaturePreview} · {c.retentionPolicy}
                          </span>
                        </td>
                        <td className="r num">${c.budgetCapUsd.toFixed(2)}</td>
                        <td className="r">
                          <span className="trn-state">
                            <span
                              className={`tf-dot ${c.status === "consumed" ? "is-jade" : "is-brass"}`}
                              aria-hidden="true"
                            />
                            {c.status}
                          </span>
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
          </section>
        </div>
      </div>
    </div>
  );
};
