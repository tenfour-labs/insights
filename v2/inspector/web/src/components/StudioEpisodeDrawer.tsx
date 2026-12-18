import { useEffect, useState } from "react";
import { Check, Code2, Cpu, Eye, GitCompare, X } from "lucide-react";
import { fetchStudioEpisode } from "../api";
import { getProductBrand } from "../brandAssets";
import type {
  MinedBehavioralSignal,
  MinedCorrectionPair,
  MinedRlvrTask,
  PairVerdict,
  StudioEpisodeAttempt,
  StudioEpisodeInspection,
} from "../types";

type DrawerTab = "timeline" | "diff" | "learn";

export type InspectableStudioItem = MinedCorrectionPair | MinedBehavioralSignal | MinedRlvrTask;

interface Props {
  item: InspectableStudioItem;
  onClose: () => void;
  onGrade: (item: InspectableStudioItem, verdict: PairVerdict) => Promise<void>;
  busy?: boolean;
}

function fmtNum(n: number | null | undefined): string {
  return Number(n || 0).toLocaleString();
}

function fidelityBadgeClass(fid: string): string {
  if (fid === "verbatim_cot") return "is-jade";
  if (fid === "provider_summary" || fid === "unknown_display") return "is-brass";
  return "is-idle";
}

function AttemptTimelineBlock({
  title,
  attempt,
  emptyLabel,
}: {
  title: string;
  attempt: StudioEpisodeAttempt;
  emptyLabel: string;
}) {
  return (
    <div className="ep-stage">
      <div className="ep-stage-h">
        <h3>{title}</h3>
        <span className="mono ep-stage-meta">
          {attempt.reasoning.length} reasoning · {attempt.toolCalls.length} tools · {attempt.assistantMessages.length} replies
          {attempt.filesTouched.length > 0 ? ` · ${attempt.filesTouched.length} files` : ""}
        </span>
      </div>

      {attempt.eventCount === 0 && <p className="trn-hint">{emptyLabel}</p>}

      {attempt.reasoning.map((rb) => (
        <div key={`r-${rb.seq}-${rb.eventId}`} className="ep-block is-reasoning">
          <div className="ep-block-h">
            <span className="mono">seq #{rb.seq} · Reasoning ({rb.model || "provider"})</span>
            <span className={`tf-state ${fidelityBadgeClass(rb.fidelity)}`}>
              {rb.fidelity}
              {rb.thinkingDisplay ? ` (${rb.thinkingDisplay})` : ""}
            </span>
          </div>
          {rb.text ? (
            <pre className="ep-pre">{rb.text}</pre>
          ) : (
            <p className="ep-empty-note">{rb.reason}</p>
          )}
          {rb.opaqueBlobs.length > 0 && (
            <div className="ep-opaque-list mono">
              {rb.opaqueBlobs.map((b, idx) => (
                <span key={`${b.field}-${idx}`} className="ep-opaque-chip">
                  opaque {b.field}: {fmtNum(b.byteCount)} B · sha256 {b.sha256.slice(0, 12)}
                </span>
              ))}
            </div>
          )}
        </div>
      ))}

      {attempt.toolCalls.map((tc) => (
        <div key={`tc-${tc.seq}-${tc.eventId}`} className="ep-block is-tool">
          <div className="ep-block-h">
            <span className="mono">
              seq #{tc.seq} · {tc.toolName} · {tc.target}
            </span>
            <span className="ep-badges">
              {tc.isCheckCommand && <span className="tf-state is-brass">check</span>}
              {tc.result && (
                <span className={`tf-state ${tc.result.isError ? "is-crimson" : "is-jade"}`}>
                  {tc.result.exitCode != null
                    ? `exit ${tc.result.exitCode}`
                    : tc.result.isError
                      ? "error"
                      : "ok"}
                </span>
              )}
            </span>
          </div>
          <pre className="ep-pre is-code">{tc.commandOrCode || tc.rawArgs}</pre>
          {tc.result && (
            <details className="ep-result-details" open={tc.result.isError || tc.isCheckCommand}>
              <summary className="mono">
                Tool output (seq #{tc.result.seq} · {fmtNum(tc.result.chars)} chars)
              </summary>
              <pre className="ep-pre is-output">{tc.result.output || "(empty output)"}</pre>
            </details>
          )}
        </div>
      ))}

      {attempt.assistantMessages.map((m) => (
        <div key={`m-${m.seq}-${m.eventId}`} className="ep-block is-reply">
          <div className="ep-block-h">
            <span className="mono">
              seq #{m.seq} · Assistant reply{m.phase ? ` (${m.phase})` : ""}
            </span>
            <span className="mono">{fmtNum(m.chars)} chars</span>
          </div>
          <pre className="ep-pre">{m.text}</pre>
        </div>
      ))}
    </div>
  );
}

export function StudioEpisodeDrawer({ item, onClose, onGrade, busy }: Props) {
  const [tab, setTab] = useState<DrawerTab>("timeline");
  const [data, setData] = useState<StudioEpisodeInspection | null>(null);
  const [loading, setLoading] = useState(true);
  const [err, setErr] = useState<string | null>(null);

  useEffect(() => {
    const ac = new AbortController();
    setLoading(true);
    setErr(null);
    fetchStudioEpisode(
      {
        humanId: item.humanId,
        product: item.product,
        sessionId: item.sessionId,
        seq: item.seq,
      },
      ac.signal
    )
      .then((res) => {
        if (!res.ok) {
          setErr(res.error || "Episode could not be loaded.");
        } else {
          setData(res);
        }
      })
      .catch((e) => {
        if ((e as Error).name !== "AbortError") setErr(String(e));
      })
      .finally(() => {
        if (!ac.signal.aborted) setLoading(false);
      });
    return () => ac.abort();
  }, [item.humanId, item.product, item.sessionId, item.seq]);

  useEffect(() => {
    const onKey = (ev: KeyboardEvent) => {
      const target = ev.target as HTMLElement | null;
      if (target && (target.tagName === "INPUT" || target.tagName === "TEXTAREA" || target.tagName === "SELECT")) {
        return;
      }
      if (ev.key === "Escape") {
        ev.preventDefault();
        onClose();
      } else if (ev.key === "1") {
        setTab("timeline");
      } else if (ev.key === "2") {
        setTab("diff");
      } else if (ev.key === "3") {
        setTab("learn");
      } else if (!busy && (ev.key === "y" || ev.key === "Y")) {
        ev.preventDefault();
        void onGrade(item, item.pairKind === "rlvr" ? "rlvr_verifiable" : "dpo_pair");
      } else if (!busy && (ev.key === "u" || ev.key === "U")) {
        ev.preventDefault();
        void onGrade(item, "versioned_skill");
      } else if (!busy && (ev.key === "n" || ev.key === "N")) {
        ev.preventDefault();
        void onGrade(item, "drop");
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [busy, item, onClose, onGrade]);

  const brand = getProductBrand(item.product);
  const keepVerdict: PairVerdict = item.pairKind === "rlvr" ? "rlvr_verifiable" : "dpo_pair";

  return (
    <div
      className="ep-backdrop"
      role="dialog"
      aria-modal="true"
      aria-label="Full untruncated episode inspector"
      onClick={(e) => {
        if (e.target === e.currentTarget) onClose();
      }}
    >
      <div className="ep-drawer">
        <header className="ep-head">
          <div className="ep-head-left">
            <div className="ep-title-row">
              <strong>{brand.label}</strong>
              <span className="mono">{item.sessionId}</span>
              <span className="mono">seq #{item.seq}</span>
              {data?.trainingPreview && (
                <span className="tf-state is-brass">{data.trainingPreview.proposedLabel}</span>
              )}
              {data?.queryMs != null && <span className="mono ep-ms">{data.queryMs} ms</span>}
            </div>
            <p className="ep-sub mono">
              {data?.cwd || item.cwd || "no cwd"}
              {data?.modelBefore || data?.modelAfter
                ? ` · ${data?.modelBefore || "?"} -> ${data?.modelAfter || "?"}`
                : ""}
            </p>
          </div>
          <div className="ep-head-actions">
            <button
              type="button"
              className="tf-btn is-primary trn-btn-sm"
              disabled={busy}
              title="Shortcut: Y"
              onClick={() => void onGrade(item, keepVerdict)}
            >
              <Check size={12} /> Keep (Y)
            </button>
            <button
              type="button"
              className="tf-btn is-quiet trn-btn-sm"
              disabled={busy}
              title="Shortcut: U"
              onClick={() => void onGrade(item, "versioned_skill")}
            >
              Skill (U)
            </button>
            <button
              type="button"
              className="tf-btn is-quiet trn-btn-sm"
              disabled={busy}
              title="Shortcut: N"
              onClick={() => void onGrade(item, "drop")}
            >
              <X size={12} /> Drop (N)
            </button>
            <button
              type="button"
              className="tf-btn is-quiet trn-btn-sm"
              aria-label="Close episode drawer"
              onClick={onClose}
            >
              <X size={14} />
            </button>
          </div>
        </header>

        <div className="ep-tabs">
          <button
            type="button"
            className={`ep-tab ${tab === "timeline" ? "is-active" : ""}`}
            onClick={() => setTab("timeline")}
          >
            <Eye size={13} /> 1. Timeline &amp; Prompts
          </button>
          <button
            type="button"
            className={`ep-tab ${tab === "diff" ? "is-active" : ""}`}
            onClick={() => setTab("diff")}
          >
            <GitCompare size={13} /> 2. Attempt 1 vs 2 Tool Diff
            {data && (
              <span className="mono ep-tab-pill">
                {data.toolDiff.attempt1ToolCount} vs {data.toolDiff.attempt2ToolCount}
              </span>
            )}
          </button>
          <button
            type="button"
            className={`ep-tab ${tab === "learn" ? "is-active" : ""}`}
            onClick={() => setTab("learn")}
          >
            <Cpu size={13} /> 3. What the Model Will Learn
            {data && (
              <span className="mono ep-tab-pill">
                {fmtNum(data.trainingPreview.supervisedTokensEstimate)} sup tok
              </span>
            )}
          </button>
        </div>

        <div className="ep-body">
          {loading && <p className="trn-hint">Loading full untruncated events from corpus.duckdb...</p>}
          {err && <p className="trn-hint">{err}</p>}

          {!loading && data && tab === "timeline" && (
            <div className="ep-timeline">
              {data.incitingPrompt && (
                <div className="ep-block is-prompt">
                  <div className="ep-block-h">
                    <span className="mono">
                      Session inciting prompt (turn #{data.incitingPrompt.turnIndex} · seq #{data.incitingPrompt.seq})
                    </span>
                    <span className="mono">{data.incitingPrompt.modality}</span>
                  </div>
                  <pre className="ep-pre">{data.incitingPrompt.text}</pre>
                </div>
              )}

              {data.attempt1Prompt &&
                (!data.incitingPrompt || data.attempt1Prompt.seq !== data.incitingPrompt.seq) && (
                  <div className="ep-block is-prompt">
                    <div className="ep-block-h">
                      <span className="mono">
                        Attempt 1 prompt (turn #{data.attempt1Prompt.turnIndex} · seq #{data.attempt1Prompt.seq})
                      </span>
                      <span className="mono">{data.attempt1Prompt.modality}</span>
                    </div>
                    <pre className="ep-pre">{data.attempt1Prompt.text}</pre>
                  </div>
                )}

              <AttemptTimelineBlock
                title={`Attempt 1 (before intervention · seq ${data.seqBounds.attempt1From}..${data.seqBounds.attempt1To})`}
                attempt={data.attempt1}
                emptyLabel="No Attempt 1 events recorded in this sequence window."
              />

              <div className="ep-block is-intervention">
                <div className="ep-block-h">
                  <span className="mono">
                    My intervention (turn #{data.intervention.turnIndex} · seq #{data.intervention.seq} · {data.intervention.signal})
                  </span>
                  <span className="mono">{data.intervention.modality}</span>
                </div>
                <pre className="ep-pre">{data.intervention.text}</pre>
              </div>

              <AttemptTimelineBlock
                title={`Attempt 2 (after intervention · seq ${data.seqBounds.attempt2From}..${data.seqBounds.attempt2To})`}
                attempt={data.attempt2}
                emptyLabel="No Attempt 2 events recorded in this sequence window."
              />

              <div className="ep-block is-outcome">
                <div className="ep-block-h">
                  <span className="mono">Observed outcome (subsequent human turn &amp; checks)</span>
                  <span className="tf-state is-brass">{data.toolDiff.checkTransition}</span>
                </div>
                {data.nextHumanTurn ? (
                  <>
                    <div className="mono ep-outcome-meta">
                      Next turn #{data.nextHumanTurn.turnIndex} (seq #{data.nextHumanTurn.seq} · {data.nextHumanTurn.signal})
                    </div>
                    <pre className="ep-pre">{data.nextHumanTurn.text}</pre>
                  </>
                ) : (
                  <p className="ep-empty-note">
                    No subsequent human turn recorded in this session. Outcome remains unconfirmed unless verified by a check or your grade.
                  </p>
                )}
              </div>
            </div>
          )}

          {!loading && data && tab === "diff" && (
            <div className="ep-diff">
              <div className="ep-diff-summary">
                <div className="ep-stat-card">
                  <span className="mono">Attempt 1 tools</span>
                  <strong>
                    {data.toolDiff.attempt1ToolCount} ({data.toolDiff.attempt1Errors} errors)
                  </strong>
                </div>
                <div className="ep-stat-card">
                  <span className="mono">Attempt 2 tools</span>
                  <strong>
                    {data.toolDiff.attempt2ToolCount} ({data.toolDiff.attempt2Errors} errors)
                  </strong>
                </div>
                <div className="ep-stat-card">
                  <span className="mono">Check transition</span>
                  <strong>{data.toolDiff.checkTransition}</strong>
                </div>
                <div className="ep-stat-card">
                  <span className="mono">New files in Attempt 2</span>
                  <strong>{data.toolDiff.addedFiles.length}</strong>
                </div>
              </div>

              {(data.toolDiff.addedToolSignatures.length > 0 || data.toolDiff.removedToolSignatures.length > 0) && (
                <div className="ep-diff-chips">
                  {data.toolDiff.addedToolSignatures.map((s, i) => (
                    <span key={`add-${i}`} className="ep-chip is-added mono">
                      + {s}
                    </span>
                  ))}
                  {data.toolDiff.removedToolSignatures.map((s, i) => (
                    <span key={`rem-${i}`} className="ep-chip is-removed mono">
                      - {s}
                    </span>
                  ))}
                </div>
              )}

              <div className="ep-diff-cols">
                <div className="ep-diff-col">
                  <h4>Attempt 1 tool calls ({data.attempt1.toolCalls.length})</h4>
                  {data.attempt1.toolCalls.length === 0 && (
                    <p className="trn-hint">No tool calls recorded in Attempt 1.</p>
                  )}
                  {data.attempt1.toolCalls.map((tc) => (
                    <div key={`d1-${tc.seq}`} className="ep-block is-tool">
                      <div className="ep-block-h">
                        <span className="mono">
                          <Code2 size={12} /> #{tc.seq} {tc.toolName}
                        </span>
                        {tc.result && (
                          <span className={`tf-state ${tc.result.isError ? "is-crimson" : "is-jade"}`}>
                            {tc.result.exitCode != null
                              ? `exit ${tc.result.exitCode}`
                              : tc.result.isError
                                ? "error"
                                : "ok"}
                          </span>
                        )}
                      </div>
                      <pre className="ep-pre is-code">{tc.commandOrCode || tc.rawArgs}</pre>
                    </div>
                  ))}
                </div>

                <div className="ep-diff-col">
                  <h4>Attempt 2 tool calls ({data.attempt2.toolCalls.length})</h4>
                  {data.attempt2.toolCalls.length === 0 && (
                    <p className="trn-hint">No tool calls recorded in Attempt 2.</p>
                  )}
                  {data.attempt2.toolCalls.map((tc) => (
                    <div key={`d2-${tc.seq}`} className="ep-block is-tool">
                      <div className="ep-block-h">
                        <span className="mono">
                          <Code2 size={12} /> #{tc.seq} {tc.toolName}
                        </span>
                        {tc.result && (
                          <span className={`tf-state ${tc.result.isError ? "is-crimson" : "is-jade"}`}>
                            {tc.result.exitCode != null
                              ? `exit ${tc.result.exitCode}`
                              : tc.result.isError
                                ? "error"
                                : "ok"}
                          </span>
                        )}
                      </div>
                      <pre className="ep-pre is-code">{tc.commandOrCode || tc.rawArgs}</pre>
                    </div>
                  ))}
                </div>
              </div>
            </div>
          )}

          {!loading && data && tab === "learn" && (
            <div className="ep-learn">
              <div className="ep-diff-summary">
                <div className="ep-stat-card">
                  <span className="mono">Estimated tokens</span>
                  <strong>
                    {fmtNum(data.trainingPreview.supervisedTokensEstimate)} / {fmtNum(data.trainingPreview.totalTokensEstimate)} supervised ({data.trainingPreview.supervisedTokenPct}%)
                  </strong>
                </div>
                <div className="ep-stat-card">
                  <span className="mono">First supervised token</span>
                  <strong>{data.trainingPreview.firstSupervisedToken}</strong>
                </div>
                <div className="ep-stat-card">
                  <span className="mono">&lt;/think&gt; guard</span>
                  <strong>{data.trainingPreview.prematureThinkCloseGuard}</strong>
                </div>
                <div className="ep-stat-card">
                  <span className="mono">Proposed label</span>
                  <strong>{data.trainingPreview.proposedLabel}</strong>
                </div>
              </div>

              <div className="ep-mass-bar-wrap">
                <div className="ep-mass-bar-lbl mono">
                  Capped component loss mass share: Tool calls &amp; code {data.trainingPreview.componentMassPct.toolCallsAndCode}% · Reasoning {data.trainingPreview.componentMassPct.reasoning}% · Terminal answer {data.trainingPreview.componentMassPct.terminalAnswer}%
                </div>
                <div className="ep-mass-bar">
                  <div
                    className="ep-mass-seg is-tools"
                    style={{ width: `${data.trainingPreview.componentMassPct.toolCallsAndCode}%` }}
                  />
                  <div
                    className="ep-mass-seg is-reasoning"
                    style={{ width: `${data.trainingPreview.componentMassPct.reasoning}%` }}
                  />
                  <div
                    className="ep-mass-seg is-answer"
                    style={{ width: `${data.trainingPreview.componentMassPct.terminalAnswer}%` }}
                  />
                </div>
                <p className="ep-empty-note">{data.trainingPreview.proposedReason}</p>
              </div>

              <div className="ep-spans">
                {data.trainingPreview.spans.map((sp, i) => (
                  <div key={`sp-${sp.seq}-${i}`} className={`ep-block ${sp.supervised ? "is-supervised" : "is-context"}`}>
                    <div className="ep-block-h">
                      <span className="mono">
                        seq #{sp.seq} · {sp.role} · {sp.component} ({fmtNum(sp.tokens)} tok)
                      </span>
                      <span className={`tf-state ${sp.supervised ? "is-jade" : "is-idle"}`}>
                        {sp.supervised
                          ? `loss mass ${sp.mass} (share ${sp.share})`
                          : "loss = 0 (context)"}
                      </span>
                    </div>
                    <pre className="ep-pre">{sp.preview}</pre>
                    <div className="ep-empty-note mono">{sp.reason}</div>
                  </div>
                ))}
              </div>

              {data.trainingPreview.omittedSpans.length > 0 && (
                <div className="ep-omitted">
                  <h4>Omitted from supervised loss ({data.trainingPreview.omittedSpans.length} spans, preserved verbatim in archive)</h4>
                  <ul>
                    {data.trainingPreview.omittedSpans.map((om, i) => (
                      <li key={`om-${om.seq}-${i}`} className="mono">
                        seq #{om.seq} · {om.kind} ({om.fidelity}, {fmtNum(om.tokens)} tok): {om.reason}
                      </li>
                    ))}
                  </ul>
                </div>
              )}
            </div>
          )}
        </div>
      </div>
    </div>
  );
}
