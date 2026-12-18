import type {
  EventKindCategoryId,
  EventsHistogramResponse,
  BatchNotePayload,
  BatchNoteResponse,
  BatchRestoreResponse,
  ContextModeStatus,
  CorpusMeta,
  EventDetailResponse,
  FailureModeId,
  FilterState,
  IntegrityResponse,
  LiveRunStatusResponse,
  LiveSessionsResponse,
  LiveSessionTailResponse,
  MessageRow,
  NotePatchPayload,
  NotesSummary,
  ObservabilityResponse,
  PairGradeRecord,
  PairVerdict,
  PassthroughStatus,
  PinAnchorRequest,
  PinAnchorResponse,
  RawEventRow,
  RlvrOverviewResponse,
  SessionReconstructResponse,
  SessionRow,
  SkydiveExposureResponse,
  SkydiveFileItem,
  SkydiveHistoryItem,
  SkydiveRecordDetail,
  SkydiveStatusResponse,
  SkydiveTaskItem,
  DecisionCardActionResponse,
  SinceLastVisitResponse,
  SteerRequest,
  SteerResponse,
  StudioCheckpointReplayRun,
  StudioEpisodeInspection,
  StudioOverviewResponse,
  StudioPairsResponse,
  StudioReplayResponse,
  TeamupDetailResponse,
  TeamupEventDetailResponse,
  TeamupIntervention,
  TeamupLaunchRequest,
  TeamupLaunchResponse,
  TeamupPreflightResponse,
  TeamupsListResponse,
  TerminalAdaptersResponse,
  TerminalFrameResponse,
  TerminalPopoutResponse,
  UserNote,
  WatcherReturnDigestResponse,
} from "./types";

async function fetchJson<T>(url: string, signal?: AbortSignal): Promise<T> {
  const res = await fetch(url, { signal });
  const data = await res.json();
  if (!res.ok) {
    throw new Error(data?.error || `HTTP ${res.status}`);
  }
  return data as T;
}

function addCsv(sp: URLSearchParams, key: string, vals: string[]) {
  if (vals.length) sp.set(key, vals.join(","));
}

function appendNoteFilters(sp: URLSearchParams, f: FilterState) {
  if (f.hasNotes) sp.set("hasNotes", "true");
  if (f.authorOverride) sp.set("authorOverride", f.authorOverride);
  if (f.sftStatus) sp.set("sftStatus", f.sftStatus);
  if (f.evalStatus) sp.set("evalStatus", f.evalStatus);
  if (f.ruleBug) sp.set("ruleBug", "true");
  if (f.noteTag) sp.set("noteTag", f.noteTag);
  if (f.noteVerdict) sp.set("noteVerdict", f.noteVerdict);
}

export function fetchMeta(signal?: AbortSignal, refresh = false): Promise<CorpusMeta> {
  return fetchJson<CorpusMeta>(refresh ? "/api/meta?refresh=1" : "/api/meta", signal);
}

export function fetchSessions(
  f: FilterState,
  signal?: AbortSignal
): Promise<{ total: number; items: SessionRow[]; queryMs: number }> {
  const sp = new URLSearchParams();
  if (f.q) sp.set("q", f.q);
  addCsv(sp, "product", f.products);
  addCsv(sp, "snapshot", f.snapshots);
  addCsv(sp, "host", f.hosts);
  addCsv(sp, "client", f.clients);
  if (f.model) sp.set("model", f.model);
  if (f.isSubagent !== "all") sp.set("isSubagent", f.isSubagent);
  if (f.tree !== "all") sp.set("tree", f.tree);
  if (f.dateFrom) sp.set("dateFrom", f.dateFrom);
  if (f.dateTo) sp.set("dateTo", f.dateTo);
  if (f.minEvents) sp.set("minEvents", f.minEvents);
  if (f.minPrompts) sp.set("minPrompts", f.minPrompts);
  if (f.hasSecret === "true" || f.hasSecret === "direct") sp.set("hasSecrets", "true");
  appendNoteFilters(sp, f);
  sp.set("sort", f.sort || "last_ts_desc");
  sp.set("limit", String(f.limit));
  sp.set("offset", String(f.offset));
  return fetchJson(`/api/sessions?${sp.toString()}`, signal);
}

export function fetchMessages(
  f: FilterState,
  signal?: AbortSignal
): Promise<{ scope: string; total: number; items: MessageRow[]; queryMs: number }> {
  const sp = new URLSearchParams();
  sp.set("scope", f.scope);
  if (f.q) {
    sp.set("q", f.q);
    sp.set("searchMode", f.searchMode);
  }
  addCsv(sp, "product", f.products);
  addCsv(sp, "snapshot", f.snapshots);
  addCsv(sp, "host", f.hosts);
  addCsv(sp, "client", f.clients);
  addCsv(sp, "author", f.authors);
  addCsv(sp, "signal", f.signals);
  addCsv(sp, "modality", f.modalities);
  addCsv(sp, "via", f.vias);
  addCsv(sp, "rule", f.rules);
  if (f.model) sp.set("model", f.model);
  if (f.isCanonical !== "all") sp.set("isCanonical", f.isCanonical);
  if (f.onMainPath !== "all") sp.set("onMainPath", f.onMainPath);
  if (f.hasSecret !== "all") sp.set("hasSecret", f.hasSecret);
  addCsv(sp, "piiKind", f.piiKinds);
  if (f.hasPii) sp.set("hasPii", "true");
  if (f.hasRemovedSpans) sp.set("hasRemovedSpans", "true");
  if (f.hasPasted) sp.set("hasPasted", "true");
  if (f.hasAttachments) sp.set("hasAttachments", "true");
  if (f.hasLabels) sp.set("hasLabels", "true");
  if (f.labelSet) sp.set("labelSet", f.labelSet);
  addCsv(sp, "benchmarkSplit", f.benchmarkSplits);
  addCsv(sp, "dataClass", f.dataClasses);
  if (f.dateFrom) sp.set("dateFrom", f.dateFrom);
  if (f.dateTo) sp.set("dateTo", f.dateTo);
  if (f.minChars) sp.set("minChars", f.minChars);
  if (f.maxChars) sp.set("maxChars", f.maxChars);
  appendNoteFilters(sp, f);
  if (f.sort) sp.set("sort", f.sort);
  sp.set("limit", String(f.limit));
  sp.set("offset", String(f.offset));
  return fetchJson(`/api/messages?${sp.toString()}`, signal);
}

export function fetchEvents(
  f: FilterState,
  signal?: AbortSignal
): Promise<{ total: number; items: RawEventRow[]; queryMs: number }> {
  const sp = new URLSearchParams();
  if (f.q) sp.set("q", f.q);
  addCsv(sp, "product", f.products);
  addCsv(sp, "snapshot", f.snapshots);
  addCsv(sp, "host", f.hosts);
  addCsv(sp, "client", f.clients);
  if (f.sessionId) sp.set("sessionId", f.sessionId);
  if (f.tool) sp.set("tool", f.tool);
  addCsv(sp, "role", f.roles);
  addCsv(sp, "kind", f.kinds);
  if (f.model) sp.set("model", f.model);
  if (f.onMainPath !== "all") sp.set("onMainPath", f.onMainPath);
  if (f.isSubagent !== "all") sp.set("isSubagent", f.isSubagent);
  if (f.hasSecret === "true" || f.hasSecret === "direct") sp.set("hasSecret", "true");
  addCsv(sp, "secretKind", f.secretKinds);
  addCsv(sp, "author", f.authors);
  addCsv(sp, "rule", f.rules);
  if (f.hasLabels) sp.set("hasLabels", "true");
  if (f.dateFrom) sp.set("dateFrom", f.dateFrom);
  if (f.dateTo) sp.set("dateTo", f.dateTo);
  appendNoteFilters(sp, f);
  sp.set("sort", f.sort || "ts_desc");
  sp.set("limit", String(f.limit));
  sp.set("offset", String(f.offset));
  return fetchJson(`/api/events?${sp.toString()}`, signal);
}

export function fetchEventsHistogram(
  bucket: "week" | "month" = "week",
  kind: EventKindCategoryId | null = null,
  signal?: AbortSignal,
  scope: "events" | "human_messages" | "all_decisions" = "events"
): Promise<EventsHistogramResponse> {
  const sp = new URLSearchParams({ bucket, scope });
  if (kind && scope === "events") sp.set("kind", kind);
  return fetchJson<EventsHistogramResponse>(`/api/events/histogram?${sp.toString()}`, signal);
}

export function fetchSession(
  product: string,
  sessionId: string,
  offset: number | null = null,
  limit = 600,
  focusSeq: number | null = null,
  signal?: AbortSignal
): Promise<SessionReconstructResponse> {
  const sp = new URLSearchParams({
    product,
    sessionId,
    limit: String(limit),
  });
  if (offset !== null) sp.set("offset", String(offset));
  if (focusSeq !== null) sp.set("focusSeq", String(focusSeq));
  return fetchJson(`/api/session?${sp.toString()}`, signal);
}

export function fetchEventDetail(
  eventId: string,
  signal?: AbortSignal
): Promise<EventDetailResponse> {
  const sp = new URLSearchParams({ eventId });
  return fetchJson(`/api/event?${sp.toString()}`, signal);
}

export function fetchTeamups(
  opts?: { q?: string; provider?: string; source?: string; refresh?: boolean },
  signal?: AbortSignal
): Promise<TeamupsListResponse> {
  const sp = new URLSearchParams();
  if (opts?.q) sp.set("q", opts.q);
  if (opts?.provider) sp.set("provider", opts.provider);
  if (opts?.source) sp.set("source", opts.source);
  if (opts?.refresh) sp.set("refresh", "1");
  const qs = sp.toString();
  return fetchJson<TeamupsListResponse>(qs ? `/api/teamups?${qs}` : "/api/teamups", signal);
}

export function fetchTeamupDetail(
  rootId: string,
  opts?: {
    launchId?: string;
    kind?: string;
    limit?: number;
    offset?: number;
    refresh?: boolean;
    focusEventId?: string;
    anchorLocator?: string;
  },
  signal?: AbortSignal
): Promise<TeamupDetailResponse> {
  const sp = new URLSearchParams({ rootId });
  if (opts?.launchId) sp.set("launchId", opts.launchId);
  if (opts?.kind) sp.set("kind", opts.kind);
  if (opts?.limit != null) sp.set("limit", String(opts.limit));
  if (opts?.offset != null) sp.set("offset", String(opts.offset));
  if (opts?.refresh) sp.set("refresh", "1");
  if (opts?.focusEventId) sp.set("focusEventId", opts.focusEventId);
  if (opts?.anchorLocator) sp.set("anchorLocator", opts.anchorLocator);
  return fetchJson<TeamupDetailResponse>(`/api/teamup?${sp.toString()}`, signal);
}

export function fetchTeamupEventDetail(
  rootId: string,
  eventId: string,
  signal?: AbortSignal
): Promise<TeamupEventDetailResponse> {
  const sp = new URLSearchParams({ rootId, eventId });
  return fetchJson<TeamupEventDetailResponse>(`/api/teamup?${sp.toString()}`, signal);
}

export function fetchIntegrity(signal?: AbortSignal): Promise<IntegrityResponse> {
  return fetchJson<IntegrityResponse>("/api/integrity", signal);
}

export function fetchObservability(
  days = 14,
  refresh = false,
  signal?: AbortSignal
): Promise<ObservabilityResponse> {
  const sp = new URLSearchParams({ days: String(days) });
  if (refresh) sp.set("refresh", "1");
  return fetchJson<ObservabilityResponse>(`/api/observability?${sp.toString()}`, signal);
}

export function fetchStudioOverview(signal?: AbortSignal): Promise<StudioOverviewResponse> {
  return fetchJson<StudioOverviewResponse>("/api/studio/overview", signal);
}

export function postStudioAdjudicate(
  payload: {
    itemId: string;
    sourceEventId: string;
    bucket: string;
    adjudicationStatus: "approved" | "rejected" | "pending";
    product?: string;
    promptPreview?: string;
    promotionText?: string;
    dataClass?: string;
    validUntilUtc?: string | null;
    rationale?: string;
    decision3ABlocked?: boolean;
    actor?: string;
    requestId?: string;
    labelGrade?: string;
    heardEventIds?: string[];
  },
  signal?: AbortSignal
): Promise<{
  ok: boolean;
  error?: string;
  code?: string;
  threatHits?: Array<{ pattern: string; rule: string }>;
  treatment?: Record<string, unknown>;
  revision?: Record<string, unknown>;
  treatmentsSummary?: Record<string, number>;
}> {
  return postActionJson("/api/studio/adjudicate", payload, signal);
}

export function postStudioReplay(
  payload: {
    itemId?: string;
    customPrompt?: string;
    systemPrompt?: string;
    revealOutcome?: boolean;
    cloudSafeOnly?: boolean;
  },
  signal?: AbortSignal
): Promise<StudioReplayResponse> {
  return postActionJson("/api/studio/replay", payload, signal);
}

export function postStudioCheckpointReplay(
  payload: {
    checkpointId: string;
    endpointUrl: string;
    modelName?: string;
    sourceKind?: "auto" | "decision_capture" | "benchmark_holdout";
    limit?: number;
    dryRun?: boolean;
    timeout?: number;
    numCtx?: number;
  },
  signal?: AbortSignal
): Promise<StudioCheckpointReplayRun & { ok: boolean; error?: string }> {
  return postActionJson("/api/studio/replay/checkpoint", payload, signal);
}

export function postStudioPromoteVersion(
  versionId: string,
  signal?: AbortSignal
): Promise<{ ok: boolean; error?: string; reasons?: string[]; version?: Record<string, unknown> }> {
  return postActionJson("/api/studio/versions/promote", { versionId }, signal);
}

export function postStudioRollbackVersion(
  signal?: AbortSignal
): Promise<{ ok: boolean; error?: string; version?: Record<string, unknown> }> {
  return postActionJson("/api/studio/versions/rollback", {}, signal);
}

export function postStudioNormalizeAdapter(
  runId: string,
  signal?: AbortSignal
): Promise<{ ok: boolean; targetDir?: string; linkMode?: string; error?: string }> {
  return postActionJson("/api/studio/adapters/normalize", { runId }, signal);
}

export function fetchStudioPairs(
  opts?: {
    limit?: number;
    rlvrLimit?: number;
    signalsLimit?: number;
    offset?: number;
    rlvrOffset?: number;
    signalsOffset?: number;
    nonAnthropicOnly?: boolean;
    product?: string;
    q?: string;
    toolsBothSides?: boolean;
  },
  signal?: AbortSignal
): Promise<StudioPairsResponse> {
  const sp = new URLSearchParams();
  if (opts?.limit != null) sp.set("limit", String(opts.limit));
  if (opts?.rlvrLimit != null) sp.set("rlvrLimit", String(opts.rlvrLimit));
  if (opts?.signalsLimit != null) sp.set("signalsLimit", String(opts.signalsLimit));
  if (opts?.offset != null && opts.offset > 0) sp.set("offset", String(opts.offset));
  if (opts?.rlvrOffset != null && opts.rlvrOffset > 0) sp.set("rlvrOffset", String(opts.rlvrOffset));
  if (opts?.signalsOffset != null && opts.signalsOffset > 0) sp.set("signalsOffset", String(opts.signalsOffset));
  if (opts?.nonAnthropicOnly) sp.set("nonAnthropicOnly", "1");
  if (opts?.product) sp.set("product", opts.product);
  if (opts?.q && opts.q.trim()) sp.set("q", opts.q.trim());
  if (opts?.toolsBothSides) sp.set("toolsBothSides", "1");
  const qs = sp.toString();
  return fetchJson<StudioPairsResponse>(`/api/studio/pairs${qs ? `?${qs}` : ""}`, signal);
}

export function fetchStudioEpisode(
  opts: { humanId?: string; product?: string; sessionId?: string; seq?: number },
  signal?: AbortSignal
): Promise<StudioEpisodeInspection> {
  const sp = new URLSearchParams();
  if (opts.humanId) sp.set("humanId", opts.humanId);
  if (opts.product) sp.set("product", opts.product);
  if (opts.sessionId) sp.set("sessionId", opts.sessionId);
  if (opts.seq != null) sp.set("seq", String(opts.seq));
  return fetchJson<StudioEpisodeInspection>(`/api/studio/episode?${sp.toString()}`, signal);
}

export function postStudioPairGrade(
  payload: {
    pairId: string;
    pairKind: "dpo" | "rlvr" | "signal" | "intervention";
    product: string;
    sessionId: string;
    seq: number;
    verdict: PairVerdict;
    failureMode?: FailureModeId;
    note?: string;
    promptPreview?: string;
    promotionText?: string;
    decision3ABlocked?: boolean;
    dataClass?: string;
    actor?: string;
    requestId?: string;
    labelGrade?: string;
    heardEventIds?: string[];
  },
  signal?: AbortSignal
): Promise<{
  ok: boolean;
  error?: string;
  code?: string;
  threatHits?: Array<{ pattern: string; rule: string }>;
  grade?: PairGradeRecord;
  revision?: Record<string, unknown>;
  gradedTotal?: number;
  byVerdict?: Record<string, number>;
  byFailureMode?: Record<string, number>;
  treatmentsSummary?: Record<string, number>;
}> {
  return postActionJson("/api/studio/pair/grade", payload, signal);
}

export function fetchRlvrOverview(signal?: AbortSignal): Promise<RlvrOverviewResponse> {
  return fetchJson<RlvrOverviewResponse>("/api/studio/rlvr/overview", signal);
}

export function postRlvrPackage(
  maxRowsPerSplit?: number,
  signal?: AbortSignal
): Promise<{ ok: boolean; error?: string; packageDir?: string; manifest?: Record<string, any> }> {
  return postActionJson(
    "/api/studio/rlvr/package",
    maxRowsPerSplit ? { maxRowsPerSplit } : {},
    signal
  );
}

export function postRlvrStage(
  payload: {
    contract: Record<string, unknown>;
    packageId?: string;
    verifyAndConsume?: boolean;
  },
  signal?: AbortSignal
): Promise<{
  ok: boolean;
  error?: string;
  runId?: string;
  status?: string;
  cliCommand?: string;
  capability?: Record<string, unknown>;
}> {
  return postActionJson("/api/studio/rlvr/stage", payload, signal);
}

let cachedActionToken: string | null = null;

export async function refreshActionToken(signal?: AbortSignal): Promise<string> {
  cachedActionToken = null;
  try {
    const res = await fetch("/api/session-token", { signal });
    if (res.ok) {
      const data = (await res.json()) as { token?: string };
      if (data?.token) {
        cachedActionToken = data.token;
        return data.token;
      }
    }
  } catch {
    // Keep token cleared so the next action retries resolution.
  }
  return "";
}

async function resolveActionToken(signal?: AbortSignal): Promise<string> {
  if (cachedActionToken) return cachedActionToken;
  if (typeof document !== "undefined") {
    const meta = document.querySelector('meta[name="tf-action-token"]');
    const content = meta?.getAttribute("content")?.trim();
    if (content) {
      cachedActionToken = content;
      return content;
    }
  }
  const res = await fetch("/api/session-token", { signal });
  if (res.ok) {
    const data = (await res.json()) as { token?: string };
    if (data?.token) {
      cachedActionToken = data.token;
      return data.token;
    }
  }
  return "";
}

async function postActionJson<T>(url: string, body: unknown, signal?: AbortSignal): Promise<T> {
  const token = await resolveActionToken(signal);
  const headers: Record<string, string> = {
    "Content-Type": "application/json",
    "X-TF-Insights-Action": "1",
  };
  if (token) {
    headers["X-TF-Insights-Token"] = token;
  }
  const res = await fetch(url, {
    method: "POST",
    headers,
    body: JSON.stringify(body),
    signal,
  });
  const data = await res.json();
  if (!res.ok) {
    throw new Error(data?.error || `HTTP ${res.status}`);
  }
  return data as T;
}

export function fetchTeamupPreflight(
  repo?: string,
  refresh = false,
  signal?: AbortSignal
): Promise<TeamupPreflightResponse> {
  const sp = new URLSearchParams();
  if (repo) sp.set("repo", repo);
  if (refresh) sp.set("refresh", "1");
  const qs = sp.toString();
  return fetchJson<TeamupPreflightResponse>(
    qs ? `/api/teamup/preflight?${qs}` : "/api/teamup/preflight",
    signal
  );
}

export function launchTeamupRun(
  payload: TeamupLaunchRequest,
  signal?: AbortSignal
): Promise<TeamupLaunchResponse> {
  return postActionJson<TeamupLaunchResponse>("/api/teamup/launch", payload, signal);
}

export function stopTeamupRun(
  payload: { runId?: string; rootId?: string },
  signal?: AbortSignal
): Promise<{ ok: boolean; status?: string; stoppedCount?: number }> {
  return postActionJson("/api/teamup/stop", payload, signal);
}

export function pinTraceAnchor(
  payload: PinAnchorRequest,
  signal?: AbortSignal
): Promise<PinAnchorResponse> {
  return postActionJson<PinAnchorResponse>("/api/teamup/anchor", payload, signal);
}

export function fetchLiveRunStatus(
  rootId: string,
  signal?: AbortSignal
): Promise<LiveRunStatusResponse> {
  const sp = new URLSearchParams({ rootId });
  return fetchJson<LiveRunStatusResponse>(`/api/teamup/live/status?${sp.toString()}`, signal);
}

export function liveTeamupStreamUrl(rootId: string, since = 0): string {
  const sp = new URLSearchParams({ rootId, since: String(Math.max(0, since)) });
  return `/api/teamup/live/stream?${sp.toString()}`;
}

export function fetchPassthroughStatus(signal?: AbortSignal): Promise<PassthroughStatus> {
  return fetchJson<PassthroughStatus>("/api/passthrough/status", signal);
}

export function togglePassthrough(
  enabled?: boolean,
  signal?: AbortSignal
): Promise<PassthroughStatus> {
  return postActionJson<PassthroughStatus>(
    "/api/passthrough/toggle",
    enabled === undefined ? {} : { enabled },
    signal
  );
}

export function fetchContextModeStatus(signal?: AbortSignal): Promise<ContextModeStatus> {
  return fetchJson<ContextModeStatus>("/api/context-mode/status", signal);
}

export function toggleContextMode(
  enabled?: boolean,
  signal?: AbortSignal
): Promise<ContextModeStatus> {
  return postActionJson<ContextModeStatus>(
    "/api/context-mode/toggle",
    enabled === undefined ? {} : { enabled },
    signal
  );
}

export function fetchTerminalAdapters(
  opts?: { cameraSafe?: boolean; refresh?: boolean },
  signal?: AbortSignal
): Promise<TerminalAdaptersResponse> {
  const sp = new URLSearchParams();
  if (opts?.cameraSafe) sp.set("cameraSafe", "1");
  if (opts?.refresh) sp.set("refresh", "1");
  const qs = sp.toString();
  return fetchJson<TerminalAdaptersResponse>(
    qs ? `/api/terminal/adapters?${qs}` : "/api/terminal/adapters",
    signal
  );
}

export function fetchTerminalFrame(
  adapter: string,
  paneId: string,
  cameraSafe = false,
  signal?: AbortSignal
): Promise<TerminalFrameResponse> {
  const sp = new URLSearchParams({
    adapter,
    paneId,
    cameraSafe: cameraSafe ? "1" : "0",
  });
  return fetchJson<TerminalFrameResponse>(`/api/terminal/frame?${sp.toString()}`, signal);
}

export function terminalStreamUrl(adapter: string, paneId: string, cameraSafe = false): string {
  const sp = new URLSearchParams({
    adapter,
    paneId,
    cameraSafe: cameraSafe ? "1" : "0",
  });
  return `/api/terminal/stream?${sp.toString()}`;
}

export function popoutTerminalPane(
  adapter: string,
  paneId: string,
  signal?: AbortSignal
): Promise<TerminalPopoutResponse> {
  return postActionJson<TerminalPopoutResponse>("/api/terminal/popout", { adapter, paneId }, signal);
}

export function buildMessageFilterQuery(f: FilterState): Record<string, string | string[] | boolean> {
  const q: Record<string, string | string[] | boolean> = { scope: f.scope };
  if (f.q) {
    q.q = f.q;
    q.searchMode = f.searchMode;
  }
  if (f.products.length) q.product = f.products;
  if (f.snapshots.length) q.snapshot = f.snapshots;
  if (f.hosts.length) q.host = f.hosts;
  if (f.clients.length) q.client = f.clients;
  if (f.authors.length) q.author = f.authors;
  if (f.signals.length) q.signal = f.signals;
  if (f.modalities.length) q.modality = f.modalities;
  if (f.vias.length) q.via = f.vias;
  if (f.rules.length) q.rule = f.rules;
  if (f.model) q.model = f.model;
  if (f.isCanonical !== "all") q.isCanonical = f.isCanonical;
  if (f.onMainPath !== "all") q.onMainPath = f.onMainPath;
  if (f.hasSecret !== "all") q.hasSecret = f.hasSecret;
  if (f.piiKinds.length) q.piiKind = f.piiKinds;
  if (f.hasPii) q.hasPii = true;
  if (f.hasRemovedSpans) q.hasRemovedSpans = true;
  if (f.hasPasted) q.hasPasted = true;
  if (f.hasAttachments) q.hasAttachments = true;
  if (f.hasLabels) q.hasLabels = true;
  if (f.labelSet) q.labelSet = f.labelSet;
  if (f.benchmarkSplits.length) q.benchmarkSplit = f.benchmarkSplits;
  if (f.dataClasses.length) q.dataClass = f.dataClasses;
  if (f.dateFrom) q.dateFrom = f.dateFrom;
  if (f.dateTo) q.dateTo = f.dateTo;
  if (f.minChars) q.minChars = f.minChars;
  if (f.maxChars) q.maxChars = f.maxChars;
  if (f.hasNotes) q.hasNotes = true;
  if (f.authorOverride) q.authorOverride = f.authorOverride;
  if (f.sftStatus) q.sftStatus = f.sftStatus;
  if (f.evalStatus) q.evalStatus = f.evalStatus;
  if (f.ruleBug) q.ruleBug = true;
  if (f.noteTag) q.noteTag = f.noteTag;
  if (f.noteVerdict) q.noteVerdict = f.noteVerdict;
  if (f.sort) q.sort = f.sort;
  return q;
}

export function buildEventFilterQuery(f: FilterState): Record<string, string | string[] | boolean> {
  const q: Record<string, string | string[] | boolean> = {};
  if (f.q) q.q = f.q;
  if (f.products.length) q.product = f.products;
  if (f.snapshots.length) q.snapshot = f.snapshots;
  if (f.hosts.length) q.host = f.hosts;
  if (f.clients.length) q.client = f.clients;
  if (f.sessionId) q.sessionId = f.sessionId;
  if (f.tool) q.tool = f.tool;
  if (f.roles.length) q.role = f.roles;
  if (f.kinds.length) q.kind = f.kinds;
  if (f.model) q.model = f.model;
  if (f.onMainPath !== "all") q.onMainPath = f.onMainPath;
  if (f.isSubagent !== "all") q.isSubagent = f.isSubagent;
  if (f.hasSecret === "true" || f.hasSecret === "direct") q.hasSecret = "true";
  if (f.secretKinds.length) q.secretKind = f.secretKinds;
  if (f.authors.length) q.author = f.authors;
  if (f.rules.length) q.rule = f.rules;
  if (f.hasLabels) q.hasLabels = true;
  if (f.dateFrom) q.dateFrom = f.dateFrom;
  if (f.dateTo) q.dateTo = f.dateTo;
  if (f.hasNotes) q.hasNotes = true;
  if (f.authorOverride) q.authorOverride = f.authorOverride;
  if (f.sftStatus) q.sftStatus = f.sftStatus;
  if (f.evalStatus) q.evalStatus = f.evalStatus;
  if (f.ruleBug) q.ruleBug = true;
  if (f.noteTag) q.noteTag = f.noteTag;
  if (f.noteVerdict) q.noteVerdict = f.noteVerdict;
  if (f.sort) q.sort = f.sort;
  return q;
}

export async function saveNote(
  payload: NotePatchPayload
): Promise<{
  ok: boolean;
  note: UserNote & { deleted?: boolean };
  previousState?: UserNote | null;
  notesSummary: NotesSummary;
}> {
  return postActionJson("/api/notes", payload);
}

export async function batchSaveNotes(payload: BatchNotePayload): Promise<BatchNoteResponse> {
  return postActionJson<BatchNoteResponse>("/api/notes/batch", payload);
}

export function fetchSkydiveStatus(
  account?: string | null,
  signal?: AbortSignal,
  windowMode?: string
): Promise<SkydiveStatusResponse> {
  const sp = new URLSearchParams();
  if (account) sp.set("account", account);
  if (windowMode && windowMode !== "all") sp.set("window", windowMode);
  const qs = sp.toString();
  return fetchJson<SkydiveStatusResponse>(`/api/skydive/status${qs ? `?${qs}` : ""}`, signal);
}

export function fetchSkydiveTasks(
  opts: {
    account?: string | null;
    filter?: string;
    tone?: string;
    q?: string;
    startTs?: number | null;
    endTs?: number | null;
    limit?: number;
    offset?: number;
  } = {},
  signal?: AbortSignal
): Promise<{
  ok: boolean;
  installed: boolean;
  accountId?: string;
  total: number;
  offset?: number;
  limit?: number;
  hasMore?: boolean;
  items: SkydiveTaskItem[];
}> {
  const sp = new URLSearchParams();
  if (opts.account) sp.set("account", opts.account);
  if (opts.filter) sp.set("filter", opts.filter);
  if (opts.tone) sp.set("tone", opts.tone);
  if (opts.q) sp.set("q", opts.q);
  if (opts.startTs != null) sp.set("startTs", String(opts.startTs));
  if (opts.endTs != null) sp.set("endTs", String(opts.endTs));
  if (opts.limit != null) sp.set("limit", String(opts.limit));
  if (opts.offset != null) sp.set("offset", String(opts.offset));
  return fetchJson(`/api/skydive/tasks?${sp.toString()}`, signal);
}

export function fetchSkydiveHistory(
  opts: {
    account?: string | null;
    taskId?: number | null;
    unlinked?: boolean;
    kind?: string;
    order?: "asc" | "desc";
    tail?: boolean;
    limit?: number;
    offset?: number;
  } = {},
  signal?: AbortSignal
): Promise<{
  ok: boolean;
  installed: boolean;
  total: number;
  offset?: number;
  limit?: number;
  hasMore?: boolean;
  truncatedBefore?: boolean;
  items: SkydiveHistoryItem[];
  files: SkydiveFileItem[];
}> {
  const sp = new URLSearchParams();
  if (opts.account) sp.set("account", opts.account);
  if (opts.taskId != null) sp.set("taskId", String(opts.taskId));
  if (opts.unlinked) sp.set("unlinked", "1");
  if (opts.kind && opts.kind !== "all") sp.set("kind", opts.kind);
  if (opts.order) sp.set("order", opts.order);
  if (opts.tail) sp.set("tail", "1");
  if (opts.limit != null) sp.set("limit", String(opts.limit));
  if (opts.offset != null) sp.set("offset", String(opts.offset));
  return fetchJson(`/api/skydive/history?${sp.toString()}`, signal);
}

export function fetchSkydiveRecord(
  kind: "task" | "history_item" | "file" | "skysight_event",
  id: string,
  account?: string | null,
  signal?: AbortSignal
): Promise<SkydiveRecordDetail> {
  const sp = new URLSearchParams({ kind, id });
  if (account) sp.set("account", account);
  return fetchJson<SkydiveRecordDetail>(`/api/skydive/record?${sp.toString()}`, signal);
}

export function fetchSkydiveExposure(
  account?: string | null,
  signal?: AbortSignal
): Promise<SkydiveExposureResponse> {
  const sp = new URLSearchParams();
  if (account) sp.set("account", account);
  const qs = sp.toString();
  return fetchJson<SkydiveExposureResponse>(`/api/skydive/exposure${qs ? `?${qs}` : ""}`, signal);
}

export function controlSkydiveApp(
  action: "focus" | "launch" | "restart" | "stop" | "open_accessibility" | "open_screen_recording",
  force?: boolean
): Promise<{ ok: boolean; status?: number; code?: string; action?: string; detail?: string; error?: string }> {
  return postActionJson("/api/skydive/control", { action, ...(force ? { force: true } : {}) });
}

export function setSkydiveAppApproval(
  bundleId: string,
  approved: boolean
): Promise<{ ok: boolean; bundleId: string; approved: boolean; approvedAppsCount: number; error?: string }> {
  return postActionJson("/api/skydive/approvals", { bundleId, approved });
}

export function setSkydiveMessagesPolicy(payload: {
  readAllowAll?: boolean;
  sendAllowAll?: boolean;
}): Promise<{
  ok: boolean;
  messagesReadAllowAll: boolean;
  messagesSendAllowAll: boolean;
  messagesReadPolicy?: string;
  error?: string;
}> {
  return postActionJson("/api/skydive/messages-policy", payload);
}

export function setSkydiveObservationBlock(
  bundleId: string,
  blocked: boolean
): Promise<{ ok: boolean; bundleId: string; blocked: boolean; blocklistCount: number; error?: string }> {
  return postActionJson("/api/skydive/observation-blocklist", { bundleId, blocked });
}

export function setSkydivePreferences(payload: {
  launcherInput?: "voiceWithEditor" | "voice" | "text";
  cursorSpeed?: "slow" | "normal" | "fast";
}): Promise<{ ok: boolean; launcherInput?: string; cursorSpeed?: string; error?: string }> {
  return postActionJson("/api/skydive/preferences", payload);
}

export function runSkydiveBackupNow(): Promise<{
  ok: boolean;
  snapshot?: string;
  outputTail?: string;
  backup?: SkydiveStatusResponse["backup"];
  error?: string;
}> {
  return postActionJson("/api/skydive/backup-now", {});
}

export function batchRestoreNotes(
  targetType: "session" | "event",
  previousStates: Record<string, UserNote | null>
): Promise<BatchRestoreResponse> {
  return postActionJson<BatchRestoreResponse>("/api/notes/batch/restore", {
    targetType,
    previousStates,
  });
}

export function submitTeamupSteer(
  payload: SteerRequest,
  signal?: AbortSignal
): Promise<SteerResponse> {
  return postActionJson<SteerResponse>("/api/teamup/steer", payload, signal);
}

export function fetchTeamupInterventions(
  rootId: string,
  runId?: string,
  signal?: AbortSignal
): Promise<{ ok: boolean; rootId: string; items: TeamupIntervention[] }> {
  const sp = new URLSearchParams({ rootId });
  if (runId) sp.set("runId", runId);
  return fetchJson(`/api/teamup/interventions?${sp.toString()}`, signal);
}

export function fetchSinceLastVisit(
  rootId: string,
  signal?: AbortSignal
): Promise<SinceLastVisitResponse> {
  const sp = new URLSearchParams({ rootId });
  return fetchJson<SinceLastVisitResponse>(`/api/teamup/since-last-visit?${sp.toString()}`, signal);
}

export function ackSinceLastVisit(
  rootId: string,
  lastMessageId?: number,
  lastRevisionSeq?: number,
  signal?: AbortSignal
): Promise<{ ok: boolean; rootId: string }> {
  return postActionJson(
    "/api/teamup/since-last-visit/ack",
    { rootId, lastMessageId, lastRevisionSeq },
    signal
  );
}

export function actOnDecisionCard(
  payload: {
    rootId: string;
    cardId: string;
    lifecycleId: string;
    offerId: string;
    actionId: string;
    note?: string;
  },
  signal?: AbortSignal
): Promise<DecisionCardActionResponse> {
  return postActionJson(
    "/api/teamup/decision-card/act",
    { ...payload, actionOrigin: "host_chrome" },
    signal
  );
}

export function fetchLiveSessions(
  opts?: { windowMinutes?: number; cameraSafe?: boolean; refresh?: boolean },
  signal?: AbortSignal
): Promise<LiveSessionsResponse> {
  const sp = new URLSearchParams();
  if (opts?.windowMinutes != null) sp.set("windowMinutes", String(opts.windowMinutes));
  if (opts?.cameraSafe) sp.set("cameraSafe", "1");
  if (opts?.refresh) sp.set("refresh", "1");
  const qs = sp.toString();
  return fetchJson<LiveSessionsResponse>(`/api/live/sessions${qs ? `?${qs}` : ""}`, signal);
}

export function fetchLiveSessionTail(
  path: string,
  opts?: { limit?: number; sinceLine?: number; cameraSafe?: boolean },
  signal?: AbortSignal
): Promise<LiveSessionTailResponse> {
  const sp = new URLSearchParams({ path });
  if (opts?.limit != null) sp.set("limit", String(opts.limit));
  if (opts?.sinceLine != null) sp.set("sinceLine", String(opts.sinceLine));
  if (opts?.cameraSafe) sp.set("cameraSafe", "1");
  return fetchJson<LiveSessionTailResponse>(`/api/live/session/tail?${sp.toString()}`, signal);
}

export function liveSessionStreamUrl(
  path: string,
  sinceLine = 0,
  cameraSafe = false,
  sinceCursor?: string | null
): string {
  const sp = new URLSearchParams({ path, sinceLine: String(sinceLine) });
  if (sinceCursor) sp.set("sinceCursor", sinceCursor);
  if (cameraSafe) sp.set("cameraSafe", "1");
  return `/api/live/session/stream?${sp.toString()}`;
}

export function fetchWatcherReturnDigest(
  opts?: { windowMinutes?: number; cameraSafe?: boolean },
  signal?: AbortSignal
): Promise<WatcherReturnDigestResponse> {
  const sp = new URLSearchParams();
  if (opts?.windowMinutes != null) sp.set("windowMinutes", String(opts.windowMinutes));
  if (opts?.cameraSafe) sp.set("cameraSafe", "1");
  const qs = sp.toString();
  return fetchJson<WatcherReturnDigestResponse>(`/api/watcher/return-digest${qs ? `?${qs}` : ""}`, signal);
}

export function postWatcherDraft(
  payload: {
    workspacePath: string;
    artifactKey: string;
    contentText: string;
    surface?: string;
    draftKind?: string;
  },
  signal?: AbortSignal
): Promise<{ ok: boolean; recorded?: boolean; reason?: string; sha256?: string }> {
  return postActionJson("/api/watcher/draft", payload, signal);
}

export function sendLiveSessionPrompt(
  payload: {
    adapter: string;
    paneId: string;
    text: string;
  },
  signal?: AbortSignal
): Promise<{
  ok: boolean;
  adapter?: string;
  paneId?: string;
  deliveredAtUtc?: string;
  chars?: number;
  detail?: string;
  error?: string;
}> {
  return postActionJson("/api/live/session/send", payload, signal);
}

export function interruptLiveSession(
  payload: {
    adapter: string;
    paneId: string;
  },
  signal?: AbortSignal
): Promise<{ ok: boolean; detail?: string; error?: string }> {
  return postActionJson("/api/live/session/interrupt", payload, signal);
}

export function startLiveChat(
  payload: {
    provider: string;
    objective: string;
    repoPath?: string;
    requestedModel?: string;
    effort?: string;
    fastMode?: boolean;
  },
  signal?: AbortSignal
): Promise<{
  ok: boolean;
  mode?: string;
  adapter?: string;
  paneId?: string;
  provider?: string;
  model?: string;
  effort?: string;
  cwd?: string;
  error?: string;
}> {
  return postActionJson("/api/live/chat/start", payload, signal);
}

export function fetchWorkbenchOverview(signal?: AbortSignal): Promise<import("./types").WorkbenchOverview> {
  return fetchJson("/api/studio/workbench/overview", signal);
}

export function fetchWorkbenchTasks(
  params: {
    collection: string;
    split?: string;
    bucket?: string;
    q?: string;
    offset?: number;
    limit?: number;
  },
  signal?: AbortSignal
): Promise<import("./types").WorkbenchTaskListResponse> {
  const qs = new URLSearchParams();
  qs.set("collection", params.collection);
  if (params.split) qs.set("split", params.split);
  if (params.bucket && params.bucket !== "all") qs.set("bucket", params.bucket);
  if (params.q && params.q.trim()) qs.set("q", params.q.trim());
  if (params.offset) qs.set("offset", String(params.offset));
  if (params.limit) qs.set("limit", String(params.limit));
  return fetchJson(`/api/studio/workbench/tasks?${qs.toString()}`, signal);
}

export function fetchWorkbenchTaskDetail(
  params: { collection: string; id: string; split?: string },
  signal?: AbortSignal
): Promise<import("./types").WorkbenchTaskDetail> {
  const qs = new URLSearchParams({ collection: params.collection, id: params.id });
  if (params.split) qs.set("split", params.split);
  return fetchJson(`/api/studio/workbench/task?${qs.toString()}`, signal);
}

export function saveWorkbenchTask(
  payload: Record<string, unknown>,
  signal?: AbortSignal
): Promise<{
  ok: boolean;
  taskKey: string;
  collection: string;
  taskId: string;
  split: string;
  revisionNum: number;
  evaluation: import("./types").WorkbenchEvaluation;
  checks: import("./types").WorkbenchCheck[];
  allPassed: boolean;
}> {
  return postActionJson("/api/studio/workbench/task/save", payload, signal);
}

export function revertWorkbenchTask(
  taskKey: string,
  signal?: AbortSignal
): Promise<{ ok: boolean; reverted: boolean; taskKey?: string; status?: string }> {
  return postActionJson("/api/studio/workbench/task/revert", { taskKey }, signal);
}

export function verifyWorkbenchTask(
  payload: Record<string, unknown>,
  signal?: AbortSignal
): Promise<import("./types").WorkbenchVerifyResponse> {
  return postActionJson("/api/studio/workbench/task/verify", payload, signal);
}
