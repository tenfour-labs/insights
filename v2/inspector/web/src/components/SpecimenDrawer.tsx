import React, { useEffect, useState } from "react";
import { AnimatePresence, motion } from "motion/react";
import { Save, X } from "lucide-react";
import { saveNote } from "../api";
import { familyOfProduct, getProductBrand } from "../brandAssets";
import type { EventDetailResponse, NotePatchPayload, NotesSummary, UserNote } from "../types";
import { FullCurationPanel } from "./AuthorControl";
import { ProcessingDiff } from "./ProcessingDiff";
import { fmtNum, fmtTs, OverlayStamps } from "./Stamps";

interface Props {
  eventId: string | null;
  detail: EventDetailResponse | null;
  loading: boolean;
  error: string | null;
  onClose: () => void;
  onOpenSession: (product: string, sessionId: string, seq: number) => void;
  onInspectEvent: (eventId: string) => void;
  onNoteSaved: (note: UserNote & { deleted?: boolean }, summary: NotesSummary) => void;
  onQuickPatch: (patch: NotePatchPayload, toastLabel: string) => void;
  /** Adds a typed search token (model:, tool:, session:) to the Logs search. */
  onAddSearchToken?: (token: string) => void;
}

const QUICK_TAGS = ["voice", "stateful", "context_dependent", "gold_prompt", "boilerplate"];
const DRAWER_EASE: [number, number, number, number] = [0.32, 0.72, 0, 1];

function toolNameOf(sourceFlags: unknown): string {
  if (sourceFlags && typeof sourceFlags === "object" && !Array.isArray(sourceFlags)) {
    const t = (sourceFlags as Record<string, unknown>).tool;
    if (typeof t === "string") return t;
  }
  return "";
}

/**
 * Event inspector. Closed at rest; opens 480px wide beside the list.
 * Shows the full untruncated event text, clickable metadata tokens, Open Thread,
 * and the three raw JSON sections, all open.
 */
export const SpecimenDrawer: React.FC<Props> = ({
  eventId,
  detail,
  loading,
  error,
  onClose,
  onOpenSession,
  onInspectEvent,
  onNoteSaved,
  onQuickPatch,
  onAddSearchToken,
}) => {
  const [tags, setTags] = useState<string[]>([]);
  const [customTag, setCustomTag] = useState("");
  const [noteText, setNoteText] = useState("");
  const [saving, setSaving] = useState(false);
  const [saveMsg, setSaveMsg] = useState("");

  const activeDetail = detail && detail.event.eventId === eventId ? detail : null;

  useEffect(() => {
    const n = activeDetail?.note;
    setTags(n?.tags || []);
    setNoteText(n?.note || "");
    setCustomTag("");
    setSaveMsg("");
  }, [eventId, activeDetail?.event.eventId, activeDetail?.note?.updatedAt]);

  const ev = activeDetail?.event;
  const dec = activeDetail?.decision;
  const hm = activeDetail?.humanMessage;
  const brand = ev ? getProductBrand(ev.product) : null;
  const tool = ev ? toolNameOf(ev.sourceFlags) : "";

  const handleSaveNote = async () => {
    if (!eventId || !ev || ev.eventId !== eventId || loading) return;
    setSaving(true);
    setSaveMsg("");
    try {
      const mergedTags = customTag.trim() ? [...tags, customTag.trim()] : tags;
      const res = await saveNote({
        targetType: "event",
        targetId: ev.eventId,
        tags: mergedTags,
        note: noteText,
        merge: true,
      });
      setTags(res.note.tags);
      setCustomTag("");
      setSaveMsg(res.note.deleted ? "Cleared" : "Saved");
      onNoteSaved(res.note, res.notesSummary);
    } catch (e) {
      setSaveMsg(String(e));
    } finally {
      setSaving(false);
    }
  };

  const token = (key: string, value: string) =>
    value ? (
      <button
        type="button"
        className="sd-token"
        onClick={() => onAddSearchToken?.(`${key}:${/\s/.test(value) ? `"${value}"` : value}`)}
        title={`Search Logs for ${key}:${value}`}
      >
        {key}:<b>{value}</b>
      </button>
    ) : null;

  return (
    <AnimatePresence>
      {eventId && (
        <motion.aside
          key="specimen-drawer"
          className="specimen-drawer"
          aria-label="Event inspector"
          initial={{ opacity: 0, transform: "translateX(12px)" }}
          animate={{ opacity: 1, transform: "translateX(0px)" }}
          exit={{ opacity: 0, transform: "translateX(12px)" }}
          transition={{ duration: 0.15, ease: DRAWER_EASE }}
        >
          <div className={`sd-head ${ev ? `card-${familyOfProduct(ev.product)}` : ""}`}>
            <div className="sd-title">
              <span>{brand ? brand.label : "Event"}</span>
              <span className="mono" title={eventId}>
                {eventId.slice(0, 10)}
              </span>
            </div>
            <div className="sd-head-actions">
              {ev && (
                <button
                  type="button"
                  className="tf-link"
                  onClick={() => onOpenSession(ev.product, ev.sessionId, ev.seq)}
                  title={`Open the thread at event #${ev.seq} (R)`}
                >
                  Open Thread ↗
                </button>
              )}
              <button type="button" className="tf-iconbtn" onClick={onClose} aria-label="Close inspector">
                <X size={15} />
              </button>
            </div>
          </div>

          <div className="sd-scroll">
            {loading && <div className="tf-note" style={{ padding: 0 }}>Loading event…</div>}
            {error && <div className="tf-note is-error" style={{ padding: 0 }}>{error}</div>}

            {activeDetail && ev && (
              <>
                <div className="sd-tokens" aria-label="Event metadata. Click a value to search Logs for it.">
                  {token("model", ev.model)}
                  {token("tool", tool)}
                  {token("session", ev.sessionId)}
                  {token("role", ev.role)}
                  {token("kind", ev.kind)}
                  <span className="sd-token is-static" title={ev.tsUtc || "no timestamp"}>
                    {fmtTs(ev.tsUtc)}
                  </span>
                </div>

                <div className="spec-section">
                  <div className="spec-title">
                    Untruncated Text <span className="num muted">({fmtNum(ev.text.length)} chars)</span>
                  </div>
                  <pre className="code-block prose-block">{ev.text || "(empty)"}</pre>
                  {dec && (
                    <ProcessingDiff
                      textRaw={ev.text}
                      textTyped={dec.textTyped}
                      pastedText={dec.pastedText}
                      removedSpans={dec.removedSpans}
                    />
                  )}
                  {hm?.replyFinalText && (
                    <>
                      <div className="spec-title" style={{ marginTop: 10 }}>
                        Paired Agent Reply
                      </div>
                      <pre className="code-block prose-block">{hm.replyFinalText}</pre>
                    </>
                  )}
                </div>

                <div className="sd-raw">
                  <details className="spec-section" open>
                    <summary className="spec-title" style={{ cursor: "pointer" }}>
                      source_flags JSON
                    </summary>
                    <pre className="code-block code-mono">
                      {JSON.stringify(ev.sourceFlags ?? null, null, 2)}
                    </pre>
                  </details>
                  <details className="spec-section" open>
                    <summary className="spec-title" style={{ cursor: "pointer" }}>
                      attachments JSON
                    </summary>
                    <pre className="code-block code-mono">
                      {JSON.stringify(ev.attachments ?? null, null, 2)}
                    </pre>
                  </details>
                  <details className="spec-section" open>
                    <summary className="spec-title" style={{ cursor: "pointer" }}>
                      content_json payload
                    </summary>
                    <pre className="code-block code-mono">
                      {JSON.stringify(ev.contentJson ?? null, null, 2)}
                    </pre>
                  </details>
                </div>

                <div className="spec-section">
                  <div className="spec-title">Warehouse Provenance</div>
                  <div className="kv-grid">
                    <span className="kv-k">Timestamp</span>
                    <span className="kv-v num">{fmtTs(ev.tsUtc)}</span>
                    <span className="kv-k">Session</span>
                    <span className="kv-v code-mono">{ev.sessionId}</span>
                    <span className="kv-k">Seq</span>
                    <span className="kv-v num">{ev.seq}</span>
                    <span className="kv-k">Host / Client</span>
                    <span className="kv-v">
                      {ev.host || "-"} / {ev.client || "-"}
                    </span>
                    <span className="kv-k">Directory</span>
                    <span className="kv-v code-mono">{ev.cwd || "-"}</span>
                    <span className="kv-k">Lake Path</span>
                    <span className="kv-v code-mono">{ev.lakePath || "-"}</span>
                    <span className="kv-k">Locator</span>
                    <span className="kv-v code-mono">{ev.locator || "-"}</span>
                  </div>
                </div>

                <details
                  className="spec-section"
                  open={Boolean(activeDetail.note?.authorOverride || activeDetail.note?.ruleBug)}
                >
                  <summary className="spec-title" style={{ cursor: "pointer" }}>
                    Classifier author override
                    {activeDetail.note?.authorOverride ? ` · ${activeDetail.note.authorOverride}` : " (secondary)"}
                  </summary>
                  <div style={{ marginTop: 8 }}>
                    <FullCurationPanel
                      eventId={eventId}
                      pipelineAuthor={dec?.author}
                      pipelineRule={dec?.rule}
                      note={activeDetail.note}
                      onPatch={onQuickPatch}
                    />
                  </div>
                </details>

                <div className="spec-section">
                  <div className="spec-title">Applied Signals &amp; Rules</div>
                  <OverlayStamps
                    author={dec?.author}
                    signal={dec?.signal}
                    modality={dec?.modality}
                    via={dec?.via}
                    rule={dec?.rule}
                    isCanonical={hm?.isCanonical}
                    onMainPath={ev.onMainPath}
                    hasSecret={hm?.hasSecret || hm?.contextHasSecret || Boolean(activeDetail.secretKind)}
                    secretKind={activeDetail.secretKind}
                    piiKinds={hm?.piiKinds}
                    labels={activeDetail.labels}
                    benchmark={activeDetail.benchmark}
                    note={activeDetail.note}
                    copyOf={dec?.copyOf}
                    showLabels
                  />
                  {dec && (
                    <div className="kv-grid" style={{ marginTop: 6 }}>
                      <span className="kv-k">Rule</span>
                      <span className="kv-v">{dec.rule || "-"}</span>
                      <span className="kv-k">Signal</span>
                      <span className="kv-v">
                        {dec.signal || "-"} · {dec.modality || "text"} ({dec.via || "direct"})
                      </span>
                      <span className="kv-k">Role / Kind</span>
                      <span className="kv-v">
                        {ev.role} / {ev.kind}
                        {ev.model ? ` · ${ev.model}` : ""}
                      </span>
                    </div>
                  )}
                </div>

                <div className="spec-section">
                  <div className="spec-title">Optional Note &amp; Tags</div>
                  <div className="sd-tags">
                    {QUICK_TAGS.map((tg) => {
                      const active = tags.includes(tg);
                      return (
                        <button
                          key={tg}
                          type="button"
                          className={`tf-pill ${active ? "is-active" : ""}`}
                          aria-pressed={active}
                          onClick={() =>
                            setTags((prev) =>
                              prev.includes(tg) ? prev.filter((x) => x !== tg) : [...prev, tg]
                            )
                          }
                        >
                          {tg}
                        </button>
                      );
                    })}
                  </div>
                  <input
                    type="text"
                    className="tf-field"
                    placeholder="Add custom tag"
                    aria-label="Custom tag"
                    value={customTag}
                    onChange={(e) => setCustomTag(e.target.value)}
                  />
                  <textarea
                    className="tf-field"
                    rows={3}
                    placeholder="Note on this turn, classifier rule, or benchmark fit"
                    aria-label="Note"
                    value={noteText}
                    onChange={(e) => setNoteText(e.target.value)}
                  />
                  <div className="sd-note-row">
                    <span>{saveMsg || "Saved locally to SQLite"}</span>
                    <button type="button" className="tf-btn" disabled={saving} onClick={handleSaveNote}>
                      <Save size={12.5} /> {saving ? "Saving…" : "Save Note"}
                    </button>
                  </div>
                </div>

                {activeDetail.labels.length > 0 && (
                  <div className="spec-section">
                    <div className="spec-title">External Labels ({activeDetail.labels.length})</div>
                    {activeDetail.labels.map((l, i) => (
                      <div key={i} style={{ fontSize: 12, lineHeight: "17px" }}>
                        <div>
                          <strong>{l.dataset}</strong> · {l.labeler} &rarr; <strong>{l.label}</strong>
                          {l.does ? ` (${l.does})` : ""}
                        </div>
                        {l.why && <div className="muted">{l.why}</div>}
                      </div>
                    ))}
                  </div>
                )}

                {(activeDetail.benchmark || activeDetail.evalRuns.length > 0) && (
                  <div className="spec-section">
                    <div className="spec-title">BenchmarkV1</div>
                    {activeDetail.benchmark && (
                      <div className="kv-grid">
                        <span className="kv-k">Split</span>
                        <span className="kv-v">{activeDetail.benchmark.split}</span>
                        <span className="kv-k">Privacy</span>
                        <span className="kv-v">{activeDetail.benchmark.dataClass}</span>
                        <span className="kv-k">Task Group</span>
                        <span className="kv-v code-mono">{activeDetail.benchmark.taskGroupId}</span>
                      </div>
                    )}
                    {activeDetail.evalRuns.map((er, i) => (
                      <div key={i} style={{ marginTop: 6 }}>
                        <div className="muted" style={{ fontSize: 11 }}>
                          {er.model} ({er.retrieval})
                        </div>
                        <pre className="code-block code-mono" style={{ marginTop: 4 }}>
                          {er.outputPreview}
                        </pre>
                      </div>
                    ))}
                  </div>
                )}

                {dec?.copyOfInfo && (
                  <div className="spec-section">
                    <div className="spec-title">Deduplication Link</div>
                    <div className="muted" style={{ fontSize: 12 }}>
                      Canonical target: {dec.copyOfInfo.product} · #{dec.copyOfInfo.seq} ·{" "}
                      <span className="num">{fmtTs(dec.copyOfInfo.tsUtc)}</span>
                    </div>
                    <div style={{ fontSize: 13 }}>{dec.copyOfInfo.textPreview}</div>
                    <button
                      type="button"
                      className="tf-btn"
                      style={{ alignSelf: "flex-start" }}
                      onClick={() => onInspectEvent(dec.copyOfInfo!.eventId)}
                    >
                      Inspect canonical row
                    </button>
                  </div>
                )}
              </>
            )}
          </div>
        </motion.aside>
      )}
    </AnimatePresence>
  );
};
