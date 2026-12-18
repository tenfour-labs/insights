export type ViewMode =
  | "live"
  | "skydive"
  | "newTeamup"
  | "sessions"
  | "messages"
  | "events"
  | "teamups"
  | "vault"
  | "observability"
  | "studio"
  | "reconstruct";
export type AuthorOverride = "" | "darrell" | "notDarrell" | "unsure";
export type CurationStatus = "" | "include" | "exclude";

export interface FacetItem {
  value: string;
  count: number;
}

export interface ProductFacet {
  value: string;
  sessions: number;
  events: number;
  darrellPrompts: number;
}

export interface NotesSummary {
  total: number;
  sessions: number;
  events: number;
  authorOverrides: FacetItem[];
  authorOverridesTotal: number;
  sftStatuses: FacetItem[];
  evalStatuses: FacetItem[];
  ruleBugs: number;
  verdicts: FacetItem[];
  tags: FacetItem[];
}

export interface CorpusMeta {
  warehouseReady?: boolean;
  dbPath: string;
  dbBytes: number;
  counts: {
    events: number;
    sessions: number;
    humanMessages: number;
    canonicalMessages: number;
    canonicalDarrell: number;
    humanDecisions: number;
    secretFlags: number;
    secretEvents?: number;
    assistantMessages?: number;
    userMessages?: number;
    labeledEvents: number;
    benchmarkRows: number;
  };
  dateRange: {
    minUtc: string | null;
    maxUtc: string | null;
  };
  facets: {
    products: ProductFacet[];
    snapshots: FacetItem[];
    hosts: FacetItem[];
    clients: FacetItem[];
    roles: FacetItem[];
    kinds: FacetItem[];
    authors: FacetItem[];
    signals: FacetItem[];
    modalities: FacetItem[];
    vias: FacetItem[];
    rules: FacetItem[];
    secretKinds: FacetItem[];
    piiKinds: FacetItem[];
    models: FacetItem[];
    tools?: FacetItem[];
    labelSets: FacetItem[];
    benchmarkSplits: FacetItem[];
    dataClasses: FacetItem[];
  };
  notesSummary: NotesSummary;
  queryMs: number;
}

export interface ExternalLabel {
  dataset: string;
  source: string;
  labeler: string;
  label: string;
  verdict: string;
  group: string;
  does: string;
  why: string;
  rule: string;
  signal: string;
  at: string;
}

export interface BenchmarkOverlay {
  split: string;
  taskGroupId: string;
  dataClass: string;
  reviser: string;
  product: string;
  sessionId: string;
}

export interface EvalRunOverlay {
  runFile: string;
  backend: string | null;
  model: string;
  retrieval: string | null;
  scores: Record<string, unknown> | null;
  outputPreview: string;
}

export interface UserNote {
  targetType: "session" | "event";
  targetId: string;
  verdict: string;
  authorOverride: AuthorOverride;
  sftStatus: CurationStatus;
  evalStatus: CurationStatus;
  ruleBug: boolean;
  tags: string[];
  note: string;
  updatedAt: string;
}

export interface NotePatchPayload {
  targetType: "session" | "event";
  targetId: string;
  verdict?: string;
  authorOverride?: AuthorOverride;
  sftStatus?: CurationStatus;
  evalStatus?: CurationStatus;
  ruleBug?: boolean;
  tags?: string[];
  note?: string;
  merge?: boolean;
}

export interface BatchNotePatch {
  verdict?: string;
  authorOverride?: AuthorOverride;
  sftStatus?: CurationStatus;
  evalStatus?: CurationStatus;
  ruleBug?: boolean;
  tags?: string[];
  note?: string;
  merge?: boolean;
  clear?: boolean;
}

export interface BatchNotePayload extends BatchNotePatch {
  targetType: "session" | "event";
  targetIds?: string[];
  applyToFilter?: boolean;
  filterMode?: "messages" | "events";
  filterQuery?: Record<string, string | string[] | boolean>;
  maxItems?: number;
}

export interface BatchNoteResponse {
  ok: boolean;
  updatedCount: number;
  totalMatched: number;
  truncated: boolean;
  affectedIds: string[];
  notesById: Record<string, UserNote | null>;
  previousStates: Record<string, UserNote | null>;
  notesSummary: NotesSummary;
}

export interface BatchRestoreResponse {
  ok: boolean;
  restoredCount: number;
  restoredNotes: Record<string, UserNote | null>;
  notesSummary: NotesSummary;
}

export interface UndoEntry {
  label: string;
  targetType: "session" | "event";
  previousStates: Record<string, UserNote | null>;
}

export interface SessionRow {
  key: string;
  product: string;
  sessionId: string;
  title: string;
  account: string;
  host: string;
  client: string;
  isSubagent: boolean;
  parentSessionId: string | null;
  cwd: string;
  firstTs: string | null;
  lastTs: string | null;
  events: number;
  darrellPrompts: number;
  models: string[];
  lakePath: string;
  snapshot: string;
  childCount: number;
  benchmarkSplits: Record<string, number>;
  note?: UserNote | null;
}

export interface MessageRow {
  id: string;
  product: string;
  client: string;
  host: string;
  sessionId: string;
  sessionTitle: string;
  seq: number;
  tsUtc: string | null;
  onMainPath: boolean;
  author: string;
  signal: string;
  modality: string;
  via: string;
  rule: string;
  copyOf: string | null;
  textTyped: string;
  textRaw: string;
  pastedChars: number;
  removedSpansCount: number;
  attachmentsCount: number;
  modelBefore: string;
  modelAfter: string;
  toolCallsAfter: number;
  modelMessagesAfter: number;
  replyPreview: string;
  chars: number;
  isCanonical: boolean;
  hasSecret: boolean;
  contextHasSecret: boolean;
  piiKinds: string[];
  snapshot: string;
  turnIndex: number | null;
  ftsScore: number | null;
  labels: ExternalLabel[];
  benchmark?: BenchmarkOverlay | null;
  evalRuns: EvalRunOverlay[];
  note?: UserNote | null;
}

export interface RawEventRow {
  eventId: string;
  product: string;
  client: string;
  host: string;
  sessionId: string;
  sessionTitle: string;
  isSubagent: boolean;
  seq: number;
  onMainPath: boolean;
  tsUtc: string | null;
  role: string;
  kind: string;
  model: string;
  textPreview: string;
  textLen: number;
  cwd: string;
  snapshot: string;
  author: string;
  signal: string;
  modality: string;
  rule: string;
  secretKind: string;
  tool?: string;
  labels: ExternalLabel[];
  benchmark?: BenchmarkOverlay | null;
  note?: UserNote | null;
}

export interface RemovedSpan {
  rule?: string;
  start?: number;
  end?: number;
  note?: string;
}

export interface SessionTreeNode {
  sessionId: string;
  parentSessionId: string | null;
  title: string;
  isSubagent: boolean;
  events: number;
  darrellPrompts: number;
  firstTs: string | null;
  lastTs: string | null;
  models: string[];
  depth: number;
  isCurrent: boolean;
}

export interface MinimapTick {
  idx: number;
  seq: number;
  eventId: string;
  role: string;
  kind: string;
  author: string;
  signal: string;
  isCanonical: boolean;
  onMainPath: boolean;
  hasSecret: boolean;
  hasPii: boolean;
  hasLabel: boolean;
  benchmarkSplit: string;
  chars: number;
}

export interface ReconstructedEvent {
  eventId: string;
  seq: number;
  nativeId: string;
  parentNativeId: string;
  onMainPath: boolean;
  tsUtc: string | null;
  role: string;
  kind: string;
  model: string;
  text: string;
  textTruncated: boolean;
  textChars: number;
  contentJson: unknown;
  contentTruncated?: boolean;
  contentBytes: number;
  attachments: unknown;
  sourceFlags: unknown;
  cwd: string;
  gitBranch: string;
  lakePath: string;
  locator: string;
  decision: {
    author: string;
    signal: string;
    modality: string;
    via: string;
    rule: string;
    copyOf: string | null;
    textTyped: string;
    pastedText: string;
    pastedChars: number;
    removedSpans: RemovedSpan[] | null;
  } | null;
  isCanonical: boolean;
  turnIndex: number | null;
  hasSecret: boolean;
  contextHasSecret: boolean;
  piiKinds: string[];
  modelBefore: string;
  modelAfter: string;
  toolCallsAfter: number | null;
  secretKind: string;
  labels: ExternalLabel[];
  benchmark?: BenchmarkOverlay | null;
  evalRuns: EvalRunOverlay[];
  note?: UserNote | null;
}

export interface SessionReconstructResponse {
  session: {
    key: string;
    product: string;
    sessionId: string;
    title: string;
    account: string;
    host: string;
    client: string;
    isSubagent: boolean;
    parentSessionId: string | null;
    cwd: string;
    firstTs: string | null;
    lastTs: string | null;
    eventsCount: number;
    darrellPrompts: number;
    models: string[];
    lakePath: string;
    snapshot: string;
    note?: UserNote | null;
    summary: {
      roles: Record<string, number>;
      kinds: Record<string, number>;
      authors: Record<string, number>;
      secrets: number;
      pii: number;
      labels: number;
      benchmark: number;
    };
  };
  tree: SessionTreeNode[];
  totalEvents: number;
  limit: number;
  offset: number;
  minimap: MinimapTick[];
  events: ReconstructedEvent[];
  queryMs: number;
}

export interface EventDetailResponse {
  event: {
    eventId: string;
    product: string;
    client: string;
    account: string;
    host: string;
    sessionId: string;
    sessionTitle: string;
    parentSessionId: string | null;
    isSubagent: boolean;
    seq: number;
    nativeId: string;
    parentNativeId: string;
    onMainPath: boolean;
    tsUtc: string | null;
    role: string;
    kind: string;
    model: string;
    text: string;
    contentJson: unknown;
    attachments: unknown;
    sourceFlags: unknown;
    cwd: string;
    gitBranch: string;
    lakePath: string;
    locator: string;
    snapshot: string;
  };
  decision: {
    author: string;
    signal: string;
    modality: string;
    via: string;
    rule: string;
    copyOf: string | null;
    copyOfInfo?: {
      eventId: string;
      product: string;
      sessionId: string;
      seq: number;
      tsUtc: string | null;
      textPreview: string;
    } | null;
    textTyped: string;
    pastedText: string;
    removedSpans: RemovedSpan[] | null;
  } | null;
  humanMessage: {
    isCanonical: boolean;
    turnIndex: number | null;
    hasSecret: boolean;
    contextHasSecret: boolean;
    piiKinds: string[];
    modelBefore: string;
    modelAfter: string;
    toolCallsAfter: number;
    modelMessagesAfter: number;
    replyFinalText: string;
    attachedText: string;
    chars: number;
  } | null;
  secretKind: string;
  labels: ExternalLabel[];
  benchmark?: BenchmarkOverlay | null;
  evalRuns: EvalRunOverlay[];
  note?: UserNote | null;
  queryMs: number;
}

export interface FilterState {
  q: string;
  searchMode: "fts" | "contains";
  products: string[];
  snapshots: string[];
  hosts: string[];
  clients: string[];
  model: string;
  dateFrom: string;
  dateTo: string;
  // Sessions
  isSubagent: "all" | "only" | "exclude";
  tree: "all" | "roots" | "children" | "hasChildren";
  minEvents: string;
  minPrompts: string;
  // Messages & Decisions
  scope: "human_messages" | "all_decisions";
  authors: string[];
  isCanonical: "all" | "true" | "false";
  onMainPath: "all" | "true" | "false";
  signals: string[];
  modalities: string[];
  vias: string[];
  rules: string[];
  hasSecret: "all" | "true" | "direct" | "false";
  piiKinds: string[];
  hasPii: boolean;
  hasRemovedSpans: boolean;
  hasPasted: boolean;
  hasAttachments: boolean;
  hasLabels: boolean;
  labelSet: string;
  benchmarkSplits: string[];
  dataClasses: string[];
  minChars: string;
  maxChars: string;
  // Events
  roles: string[];
  kinds: string[];
  secretKinds: string[];
  tool: string;
  sessionId: string;
  // Personal overrides & notes
  hasNotes: boolean;
  authorOverride: "" | "any" | "darrell" | "notDarrell" | "unsure";
  sftStatus: CurationStatus;
  evalStatus: CurationStatus;
  ruleBug: boolean;
  noteVerdict: string;
  noteTag: string;
  // Sort & Pagination
  sort: string;
  limit: number;
  offset: number;
}

export const INITIAL_FILTERS: FilterState = {
  q: "",
  searchMode: "fts",
  products: [],
  snapshots: [],
  hosts: [],
  clients: [],
  model: "",
  dateFrom: "",
  dateTo: "",
  isSubagent: "all",
  tree: "all",
  minEvents: "",
  minPrompts: "",
  scope: "human_messages",
  authors: [],
  isCanonical: "all",
  onMainPath: "all",
  signals: [],
  modalities: [],
  vias: [],
  rules: [],
  hasSecret: "all",
  piiKinds: [],
  hasPii: false,
  hasRemovedSpans: false,
  hasPasted: false,
  hasAttachments: false,
  hasLabels: false,
  labelSet: "",
  benchmarkSplits: [],
  dataClasses: [],
  minChars: "",
  maxChars: "",
  roles: [],
  kinds: [],
  secretKinds: [],
  tool: "",
  sessionId: "",
  hasNotes: false,
  authorOverride: "",
  sftStatus: "",
  evalStatus: "",
  ruleBug: false,
  noteVerdict: "",
  noteTag: "",
  sort: "last_ts_desc",
  limit: 50,
  offset: 0,
};

export interface TeamupRootSummary {
  rootId: string;
  label: string;
  repoName: string;
  source: string;
  rootPath: string;
  isFirstProof: boolean;
  hasBoard: boolean;
  launchCount: number;
  attemptCount: number;
  providerSessionCount: number;
  completedCount: number;
  timeoutCount: number;
  errorCount: number;
  providers: string[];
  models: string[];
  boardMessageCount: number;
  findingCount: number;
  verifiedFindingCount: number;
  roundCount: number;
  thinkingCount: number;
  thinkingChars: number;
  opaqueBlockCount: number;
  traceAnchorCount: number;
  quotedExcerptCount: number;
  dedupedCostUsd: number | null;
  sumLaunchReportedCostUsd: number | null;
  hasCumulativeResumedCost: boolean;
  earliestTsUtc: string | null;
  latestTsUtc: string | null;
}

export interface TeamupsSummaryCounts {
  totalRoots: number;
  totalLaunches: number;
  totalCompleted: number;
  totalTimeouts: number;
  totalFindings: number;
  totalVerifiedFindings: number;
  totalBoardMessages: number;
  totalDedupedCostUsd: number;
}

export interface TeamupsListResponse {
  total: number;
  summary: TeamupsSummaryCounts;
  items: TeamupRootSummary[];
  queryMs: number;
}

export interface TeamupBillingObservation {
  billingId: string;
  launchId: string;
  launchName: string;
  attemptId: string;
  provider: string;
  providerSessionId: string | null;
  model: string | null;
  scope: string;
  costScope: string;
  costStatus: string;
  costUsd: number | null;
  inputTokens: number | null;
  cacheReadInputTokens: number | null;
  cacheCreationInputTokens: number | null;
  outputTokens: number | null;
  thinkingTokens: number | null;
  durationMs: number | null;
  numTurns: number | null;
  observedIn: string[];
  dedupedDuplicateReports: number;
  includedInLaunchTotal: boolean;
}

export interface TeamupLaunchStats {
  decodedEvents: number;
  thinkingCount: number;
  thinkingChars: number;
  toolCallCount: number;
  toolResultCount: number;
  opaqueBlockCount: number;
}

export interface TeamupLaunch {
  launchId: string;
  launchName: string;
  isFirstProofLaunch: boolean;
  runDir: string;
  provider: string;
  agent: string;
  model: string;
  state: string;
  exitCode: number | null;
  providerSessionId: string | null;
  thread: string | null;
  cwd: string;
  briefPath: string;
  openMode: boolean;
  writeMode: boolean;
  startedUtc: string | null;
  endedUtc: string | null;
  verdict: string | null;
  verdictText: string | null;
  rawEventLineCount: number;
  eventsSha256: string | null;
  resultSha256: string | null;
  decisionCapture?: {
    schema_version?: string;
    decision_id?: string;
    contract?: {
      wrapper_mode?: string;
      wrapper_sha256?: string;
    };
    served?: {
      prompt_sha256?: string;
      prompt_bytes?: number;
      segments?: Array<{
        kind: string;
        origin: string;
        start_byte: number;
        end_byte: number;
        byte_length: number;
        sha256: string;
      }>;
    };
    execution?: {
      requested_model?: string | null;
      observed_model?: string | null;
      requested_effort?: string | null;
    };
    actions?: {
      tool_call_count?: number;
    };
  } | null;
  promptPreview: string;
  promptChars: number;
  replyPreview: string;
  replyChars: number;
  canonicalBilling: TeamupBillingObservation | null;
  stats: TeamupLaunchStats;
}

export interface TeamupAttempt {
  attemptId: string;
  launchId: string;
  launchName: string;
  attemptIndex: number;
  provider: string;
  providerSessionId: string | null;
  model: string;
  state: string;
  exitCode: number | null;
  startedUtc: string | null;
  endedUtc: string | null;
  rawEventLineCount: number;
}

export interface TeamupProviderSession {
  provider: string;
  providerSessionId: string;
  models: string[];
  launchIds: string[];
  launchNames: string[];
  attemptCount: number;
  states: string[];
  rawEventLineCount: number;
  thinkingCount: number;
  thinkingChars: number;
  opaqueBlockCount: number;
  earliestTsUtc: string | null;
  latestTsUtc: string | null;
  inferredFromTimestamps: boolean;
}

export interface TeamupTraceAnchor {
  type: string;
  anchor_id?: string;
  launch_id?: string;
  provider?: string;
  session_id?: string;
  event_id?: string;
  event_seq?: number | null;
  byte_offset?: number | null;
  locator?: string;
  label?: string;
  path?: string;
  line?: string;
  ref?: string;
  excerpt?: string;
}

export interface TeamupBoardAgent {
  name: string;
  provider: string;
  parent: string | null;
  registeredTs: string | null;
  lastSeenTs: string | null;
  meta: Record<string, unknown>;
}

export interface TeamupBoardRound {
  id: number | string | null;
  thread: string;
  agent: string;
  session: string;
  tsUtc: string | null;
}

export interface TeamupBoardMessage {
  id: number | string;
  tsUtc: string | null;
  sender: string;
  recipient: string;
  thread: string;
  kind: string;
  body: string;
  refs: string;
  replyTo: number | string | null;
  status: string;
  traceAnchors: TeamupTraceAnchor[];
  quotedReasoningExcerpts: string[];
}

export interface TeamupBoardFinding {
  id: number | string;
  thread: string;
  key: string;
  severity: string;
  location: string;
  body: string;
  reporter: string;
  round: number | null;
  state: string;
  fixer: string | null;
  commitSha: string | null;
  proof: string;
  reason: string | null;
  checkOutput: string;
  proofCwd: string;
  revision: number | null;
  createdTsUtc: string | null;
  updatedTsUtc: string | null;
  proofMode: "inspect_only";
  proofExecutable: false;
}

export interface TeamupBoard {
  exists: boolean;
  boardPath: string | null;
  boardSha256: string | null;
  stats: {
    agents: number;
    messages: number;
    findings: number;
    verifiedFindings: number;
    rounds: number;
    traceAnchors: number;
    quotedExcerpts: number;
  };
  agents: TeamupBoardAgent[];
  rounds: TeamupBoardRound[];
  messages: TeamupBoardMessage[];
  findings: TeamupBoardFinding[];
  traceAnchors?: Record<string, unknown>[];
  teamRuns?: Record<string, unknown>[];
  teamParticipants?: Record<string, unknown>[];
  interventions?: TeamupIntervention[];
}

export interface TeamupIntervention {
  intervention_id: string;
  run_id: string;
  participant_id?: string | null;
  launch_id?: string | null;
  provider?: string | null;
  provider_session_id?: string | null;
  expected_turn_id?: string | null;
  pane_id?: string | null;
  pane_generation?: string | null;
  claim_generation: number;
  state:
    | "saved"
    | "dispatched"
    | "queued_for_next_turn"
    | "accepted_by_turn"
    | "recorded_in_transcript"
    | "handled"
    | "observed"
    | "rejected"
    | "expired"
    | "outcome_unknown";
  delivery_stage?: string;
  target_mode: string;
  correction_text: string;
  anchor_id?: string | null;
  quoted_excerpt?: string | null;
  board_message_id?: number | null;
  orchestrator_notice_msg_id?: number | null;
  receipt?: Record<string, unknown>;
  steered: boolean;
  transcript_entry_id?: string | null;
  transcript_parent_id?: string | null;
  handled_launch_id?: string | null;
  handled_at?: string | null;
  created_at: string;
  updated_at: string;
}

export interface TeamupOpaqueField {
  field: string;
  chars: number;
  bytes: number;
  sha256: string;
}

export interface TeamupEvent {
  eventId: string;
  launchId: string;
  launchName: string;
  attemptId: string;
  attemptIndex: number;
  provider: string;
  providerSessionId: string | null;
  model: string;
  seq: number;
  lineNo: number;
  blockIndex: number;
  tsUtc: string | null;
  tsSource?: "event" | "rollout" | "inferred_launch_start" | string;
  nativeId: string;
  role: string;
  kind: string;
  text: string;
  textTruncated: boolean;
  textChars: number;
  contentJson: unknown;
  contentTruncated: boolean;
  contentBytes: number;
  opaqueFields: TeamupOpaqueField[];
  locator: string;
  sourceFlags: Record<string, unknown>;
}

export interface TeamupDetailResponse {
  root: {
    rootId: string;
    label: string;
    repoName: string;
    source: string;
    rootPath: string;
    isFirstProof: boolean;
    hasBoard: boolean;
    providers: string[];
    models: string[];
    earliestTsUtc: string | null;
    latestTsUtc: string | null;
    timestampInferenceUsed: boolean;
    inferredLinksCount: number;
  };
  summary: {
    launchCount: number;
    attemptCount: number;
    providerSessionCount: number;
    completedCount: number;
    timeoutCount: number;
    errorCount: number;
    rawEventLineCount: number;
    decodedEventCount: number;
    thinkingCount: number;
    thinkingChars: number;
    opaqueBlockCount: number;
    boardMessageCount: number;
    findingCount: number;
    verifiedFindingCount: number;
    roundCount: number;
    traceAnchorCount: number;
    quotedExcerptCount: number;
  };
  usageSummary: {
    perLaunchReportedCostUsd: Record<string, number>;
    dedupedTotalCostUsd: number | null;
    sumLaunchReportedCostUsd: number | null;
    hasCumulativeResumedCost: boolean;
    dedupedDuplicateReports: number;
  };
  launches: TeamupLaunch[];
  attempts: TeamupAttempt[];
  providerSessions: TeamupProviderSession[];
  billingObservations: TeamupBillingObservation[];
  board: TeamupBoard;
  totalEvents: number;
  limit: number;
  offset: number;
  focusedEventId?: string | null;
  events: TeamupEvent[];
  queryMs: number;
}

export interface TeamupEventDetailResponse {
  rootId: string;
  event: TeamupEvent;
  queryMs: number;
}

export interface IntegrityInvariantItem {
  id: string;
  title?: string;
  name?: string;
  enabled: boolean;
  severity?: string;
  summary?: string;
  description?: string;
  ownerDirective?: string;
  rules?: Record<string, unknown>;
}

export interface IntegrityProviderAlert {
  provider: string;
  label: string;
  entryCount: number;
  caughtCutsCount: number;
  latestModel: string | null;
  latestSessionId: string | null;
  latestResolution: string | null;
  status: string;
}

export interface IntegrityCaughtCut {
  invariant_id: string;
  action: string;
  summary: string;
  original_draft_lines?: string[];
  resolution?: string;
}

export interface IntegrityLedgerEntry {
  entry_id: string;
  timestamp_utc: string;
  recorded_at_utc?: string;
  repository?: string;
  provider: string;
  model: string;
  effort?: string;
  cli_version?: string;
  session_id: string;
  event_type?: string;
  violated_invariants?: string[];
  caught_cuts_count?: number;
  caught_cuts?: IntegrityCaughtCut[];
  diff_excerpt?: string;
  owner_reversal_status?: string;
  owner?: string;
  owner_reversal_timestamp_utc?: string;
  preserved_verified_engineering_catches?: string[];
  rollout_path?: string;
  artifact_path?: string;
}

export interface IntegrityTierStatus {
  tier: string;
  name: string;
  endpoint?: string;
  status: string;
  detail: string;
}

export interface IntegrityCategoryStat {
  files?: number;
  bytes?: number;
  count?: number;
}

export interface IntegrityRescueArchive {
  exists: boolean;
  manifestPath: string;
  snapshot?: string;
  createdAtUtc?: string;
  totalFiles?: number;
  totalBytes?: number;
  manifestLocked0444?: boolean;
  sqliteBackupsVerified?: number;
  teamupRunRoots?: number;
  teamupBoardsBackedUp?: number;
  byCategory?: Record<string, IntegrityCategoryStat>;
  x10ReadOnlyChecks?: Array<Record<string, unknown>>;
  error?: string;
}

export interface IntegrityFirstProofBilling {
  launchId: string;
  launchName: string;
  costUsd: number;
  costScope: string;
  inputTokens: number;
  cacheReadTokens: number;
  cacheWriteTokens: number;
  outputTokens: number;
  dedupedDuplicateReports: number;
}

export interface IntegrityFirstProofReplay {
  ok: boolean;
  orderIndependentEventIdParity: boolean;
  launchCount: number;
  decodedRootLaunchCount: number;
  eventLineCount: number;
  distinctProviderSessions: string[];
  completions: number;
  timeouts: number;
  timestampInferenceUsed: boolean;
  claudeBilling: IntegrityFirstProofBilling[];
}

export interface IntegrityRestoreDrill {
  exists: boolean;
  path: string;
  ok?: boolean;
  status?: string;
  verifiedAtUtc?: string;
  durationSeconds?: number;
  rescueSnapshot?: string;
  restoredFileCount?: number;
  restoredBytes?: number;
  sha256VerifiedCount?: number;
  sha256MismatchCount?: number;
  categoriesVerified?: string[];
  sqliteTotalExpected?: number;
  sqliteIntegrityPassed?: number;
  sqliteIntegrityFailed?: number;
  sqliteBoardsRestored?: number;
  sqliteBoardFindingsTotal?: number;
  sqliteBoardMessagesTotal?: number;
  tempDirCleaned?: boolean;
  firstProofReplay?: IntegrityFirstProofReplay | null;
  error?: string;
}

export interface IntegrityResponse {
  invariants: {
    exists: boolean;
    path: string;
    schemaVersion: string | null;
    manifestId: string | null;
    policyOwner: string | null;
    effectiveDate: string | null;
    overrideFlag: string | null;
    enabledCount: number;
    totalCount: number;
    protectedPathsCount: number;
    requiredCaptureFlags: Array<Record<string, unknown>>;
    items: IntegrityInvariantItem[];
  };
  ledger: {
    exists: boolean;
    path: string;
    totalEntries: number;
    totalCaughtCuts: number;
    byProvider: IntegrityProviderAlert[];
    entries: IntegrityLedgerEntry[];
  };
  fourTierStack: IntegrityTierStatus[];
  rescueArchive: IntegrityRescueArchive;
  restoreDrill: IntegrityRestoreDrill;
  claudeRetention: {
    exists: boolean;
    settingsPath: string;
    cleanupPeriodDays: number | null;
    showThinkingSummaries: boolean | null;
    retentionProtected: boolean;
    backupExists: boolean;
    backupPath: string;
  };
  codexConfig: {
    configPath: string;
    modelReasoningSummary: string | null;
  };
  launchd: {
    label: string;
    plistPath: string;
    plistInstalled: boolean;
    loaded: boolean;
    state: string;
    schedule?: string;
  };
  contextMode?: ContextModeStatus;
  queryMs: number;
}

/* =====================================================================
 * PHASE 2: LIVE TEAMUP KICKOFF, SSE SUPERVISION, PASS-THROUGH & TERMINAL
 * ===================================================================== */

export interface ContextModeAgentStatus {
  installed: boolean;
  mcpConfigured: boolean;
  hooksConfigured: boolean;
}

export interface ContextModeStats {
  dataDir: string;
  dbCount: number;
  dbBytes: number;
  sessions: number;
  calls: number;
  sandboxBytes: number;
  returnedBytes: number;
  bytesSaved: number;
  savedPct: number;
  sourcesCount: number;
  chunksCount: number;
  sourcesBytes: number;
  replacedCalls: number;
  redirectedCalls: number;
  hookErrorCount: number;
}

export interface ContextModeStatus {
  ok?: boolean;
  defaultEnabled: boolean;
  enabled: boolean;
  installed: boolean;
  cliAvailable: boolean;
  bundlePath: string;
  cliPath: string;
  version: string;
  license: string;
  zeroTelemetryVerified: boolean;
  providerTelemetryOff: {
    claude: boolean;
    codex: boolean;
    gemini: boolean;
  };
  agents: Record<string, ContextModeAgentStatus>;
  activeAgents: string[];
  activeAgentCount: number;
  totalAgents: number;
  stats: ContextModeStats;
}

export interface PassthroughStatus {
  ok?: boolean;
  running: boolean;
  host?: string;
  port?: number | null;
  baseUrl?: string | null;
  anthropicBaseUrl?: string | null;
  openaiBaseUrl?: string | null;
  requestsCaptured?: number;
  sseEventsCaptured?: number;
  opaqueBlobsPreserved?: number;
  bytesCaptured?: number;
  journalPath?: string | null;
}

export interface PreflightProvider {
  id: string;
  label: string;
  available: boolean;
  authStatus: string;
  detail?: string;
  defaultModel?: string;
  defaultEffort?: string;
  models?: string[];
  efforts?: string[];
  supportedInTeamup?: boolean;
  supportsFastMode?: boolean;
  defaultFastMode?: boolean;
  modelEfforts?: Record<string, string[]>;
}

export interface PreflightRepoOption {
  path: string;
  name: string;
  branch?: string;
}

export interface TeamupPreflightResponse {
  ok?: boolean;
  repoPath: string;
  repoName?: string;
  branch: string;
  headSha: string;
  dirtyCount: number;
  omittedLocalChangesCount: number;
  providers: PreflightProvider[];
  captureTiers: IntegrityTierStatus[];
  passthrough: PassthroughStatus;
  contextMode?: ContextModeStatus;
  allowedRepos: Array<string | PreflightRepoOption>;
  /** Which optional launch tools this machine has. Absent on servers that predate the field. */
  chatLauncher?: { herdrAvailable: boolean; teamupAvailable: boolean; allowedRepoRoots: string[] };
  queryMs?: number;
}

export interface LaunchParticipantSpec {
  provider: string;
  role: string;
  requestedModel: string;
  effort: string;
  accessMode: "read_only" | "worktree";
  worktreeName: string;
  assignmentBrief?: string;
  writableScope?: string;
}

export interface TeamupLaunchRequest {
  repoPath: string;
  objective: string;
  orchestrator: string;
  participants: LaunchParticipantSpec[];
  enablePassthrough: boolean;
  enableContextMode?: boolean;
  openMode: boolean;
  dryRun?: boolean;
}

export interface TeamupLaunchResponse {
  ok: boolean;
  runId: string;
  rootId: string;
  status: string;
  passthrough?: PassthroughStatus | null;
  participants?: Array<Record<string, unknown>>;
  error?: string;
}

export interface PinAnchorRequest {
  rootId: string;
  messageId?: number | string | null;
  launchId: string;
  provider: string;
  providerSessionId?: string | null;
  eventSeq: number;
  byteOffset?: number;
  rawLocator: string;
  quotedExcerpt: string;
  postBoardMessage?: boolean;
}

export interface PinAnchorResponse {
  ok: boolean;
  anchor?: Record<string, unknown>;
  boardMessage?: Record<string, unknown> | null;
  error?: string;
}

export interface LiveRunStatusResponse {
  ok?: boolean;
  active?: boolean;
  runId?: string | null;
  rootId: string;
  status: string;
  participants?: Array<Record<string, unknown>>;
  passthrough?: PassthroughStatus | null;
  cursorSeq: number;
}

export interface LiveStreamPayload {
  type?: string;
  cursorSeq?: number;
  cursor_seq?: number;
  seq?: number;
  event?: TeamupEvent;
  message?: Record<string, unknown>;
  anchor?: Record<string, unknown>;
  participant?: Record<string, unknown>;
  status?: string;
  tsUtc?: string;
  [key: string]: unknown;
}

export interface TerminalAdapterInfo {
  id: string;
  name: string;
  installed: boolean;
  binaryPath?: string | null;
  version?: string | null;
  status: string;
  canDiscover: boolean;
  canObserveFrame: boolean;
  canStream: boolean;
  canFocusExternal: boolean;
  canPopOut: boolean;
  canAttachInteractive: boolean;
  unsupportedNotes?: string[];
}

export interface TerminalPaneInfo {
  adapter: string;
  paneId: string;
  title?: string;
  cwd?: string;
  agentState?: string | null;
  providerSessionId?: string | null;
  bindingConfidence?: string;
  workspace?: string | null;
  tab?: string | null;
}

export interface TerminalAdaptersResponse {
  ok: boolean;
  adapters: TerminalAdapterInfo[];
  panes: TerminalPaneInfo[];
  preferredAdapter: string | null;
  observedAtUtc?: string;
}

export interface TerminalStyledSegment {
  text: string;
  fg?: string | null;
  bg?: string | null;
  bold?: boolean;
  dim?: boolean;
  italic?: boolean;
  underline?: boolean;
  inverse?: boolean;
  strike?: boolean;
}

export interface TerminalStructuredLine {
  text?: string;
  segments?: TerminalStyledSegment[];
}

export interface TerminalFrameResponse {
  ok: boolean;
  adapter: string;
  paneId: string;
  title?: string;
  cwd?: string;
  mode: "observe_only" | string;
  stale: boolean;
  bindingConfidence?: string;
  providerSessionId?: string | null;
  frameAgeMs?: number | null;
  ansiText?: string;
  lines?: Array<string | TerminalStructuredLine>;
  popoutSupported?: boolean;
  attachCommand?: string | null;
  error?: string;
}

export interface TerminalPopoutResponse {
  ok: boolean;
  mode?: string;
  command?: string | null;
  message?: string;
  error?: string;
}

export interface SteerRequest {
  rootId: string;
  runId?: string;
  targetMode?: "turn_steer" | "next_turn_queue" | "board_correction_only";
  provider?: string;
  participantId?: string;
  launchId?: string;
  providerSessionId?: string | null;
  expectedTurnId?: string;
  paneId?: string;
  paneGeneration?: string;
  terminalAdapter?: string;
  rawLocator?: string;
  quotedExcerpt?: string;
  eventSeq?: number;
  byteOffset?: number;
  eventUnbound?: boolean;
  correctionText: string;
  orchestrator?: string;
}

export interface SteerResponse {
  ok: boolean;
  status?: number;
  code?: string;
  error?: string;
  intervention?: TeamupIntervention | null;
  boardMessage?: TeamupBoardMessage | null;
  orchestratorNotice?: TeamupBoardMessage | null;
  anchor?: Record<string, unknown> | null;
}

export interface RepetitionCallRef {
  source?: string | null;
  launchName?: string | null;
  callId?: string | null;
  lineNo?: number | null;
  tsUtc?: string | null;
}

export interface RepetitionNotice {
  identity: string;
  scopeId?: string;
  liveId?: string;
  sessionId?: string;
  provider?: string;
  label?: string;
  toolName: string;
  operationPreview: string;
  count: number;
  threshold: number;
  outcome: "failed" | "worked" | "unknown" | string;
  first: RepetitionCallRef;
  latest: RepetitionCallRef;
}

export interface DecisionCardAction {
  id: string;
  label: string;
  effect?: string;
  until?: string;
  critique?: boolean;
}

export interface DecisionCard {
  cardId: string;
  rootId: string;
  kind: string;
  targetId: string;
  title: string;
  summary: string;
  severity: string;
  lifecycleId: string;
  offerId: string;
  actions: DecisionCardAction[];
  bridgeActionIds: string[];
  traceTarget: {
    rootId?: string;
    launchId?: string | null;
    launchName?: string | null;
    locator?: string | null;
    lineNo?: number | null;
    firstLineNo?: number | null;
    messageId?: number | string | null;
    findingKey?: string | null;
    callId?: string | null;
    firstCallId?: string | null;
  };
}

export interface SortDecision {
  rule: string;
  whoseTurn: "human" | "agent" | "nobody" | string;
  needsHumanNow: boolean;
  continuesAutonomously: boolean;
  reason: string;
}

export interface SinceLastVisitResponse {
  ok: boolean;
  rootId: string;
  viewerKey: string;
  hasUnseen: boolean;
  cursor: {
    lastSeenTs: string | null;
    lastMessageId: number;
    latestMessageId?: number;
    lastRevisionSeq?: number;
    latestRevisionSeq?: number;
  };
  sortDecision?: SortDecision;
  blockingDecisions: Array<{
    type: string;
    id: number | string;
    summary: string;
    sender?: string;
    severity?: string;
    tsUtc?: string | null;
  }>;
  unresolvedDisagreements: Array<{
    type: string;
    id: number | string;
    summary: string;
    sender?: string;
    severity?: string;
    tsUtc?: string | null;
  }>;
  repetitions?: RepetitionNotice[];
  decisionCards?: DecisionCard[];
  recentCardObservations?: Array<Record<string, unknown>>;
  fiveQuestions?: {
    lastDecision: {
      source: string;
      id: number | string;
      kind: string;
      summary: string;
      tsUtc?: string | null;
    } | null;
    whatChanged: {
      total: number;
      messages: number;
      findings: number;
      interventions: number;
      fromSeq?: number;
      toSeq?: number;
    };
    activeDisagreements: Array<Record<string, unknown>>;
    continuesAutonomously: Array<{
      type: string;
      id: string;
      label: string;
      summary: string;
    }>;
    needsHumanActionNow: Array<Record<string, unknown>>;
  };
  changesSinceLastVisit: {
    newMessagesCount: number;
    newFindingsCount: number;
    newInterventionsCount: number;
    items: Array<{
      type: string;
      id: number | string;
      revisionSeq?: number | null;
      title: string;
      summary: string;
      tsUtc?: string | null;
    }>;
  };
  nextAction: string;
}

export interface DecisionCardActionResponse {
  ok: boolean;
  status?: number;
  code?: string;
  error?: string;
  observation?: Record<string, unknown>;
  traceTarget?: DecisionCard["traceTarget"];
  currentCard?: DecisionCard | null;
  sinceLastVisit?: SinceLastVisitResponse;
}

export interface ObservabilityFrictionDetector {
  id: string;
  title: string;
  status: "ok" | "warn" | "alert" | string;
  metric: string;
  detail: string;
}

export interface ObservabilityWatchdogModelRow {
  model: string;
  cliVersion: string;
  sessions: number;
  reasoningBlocks: number;
  withSummary: number;
  emptySummary: number;
  summaryCoveragePct: number | null;
  encryptedCoveragePct: number | null;
  turnContextSummaryNoneCount: number;
  turnContextTotalCount: number;
}

export interface ObservabilityWatchdogAlert {
  severity: "warning" | "info" | string;
  code: string;
  model: string;
  cliVersion: string;
  detail: string;
}

export interface ObservabilityResponse {
  ok: boolean;
  /** False, with `empty` true, before the local warehouse is built. Every other field is then absent. */
  warehouseReady?: boolean;
  empty?: boolean;
  generatedAtUtc: string;
  windowDays: number;
  cached: boolean;
  queryMs: number;
  attention: {
    available: boolean;
    dbPath: string;
    windowDays: number;
    earliestTsUtc?: string | null;
    latestTsUtc?: string | null;
    attendedFocusHours: number;
    rawFocusHours: number;
    idleOverlapHours: number;
    contextSwitches: number;
    switchesPerAttendedHour: number;
    attentionHygiene?: {
      deepWorkSharePct: number;
      longestFocusBlockMin: number;
      medianFocusBlockMin: number;
      blocks15mPlus: number;
      totalFocusBlocks: number;
    };
    topApps: Array<{
      app: string;
      attendedMinutes: number;
      sharePct: number;
    }>;
    dailyFocus: Array<{
      day: string;
      attendedHours: number;
      switches: number;
    }>;
    voice: {
      totalEvents: number;
      okCount?: number;
      okRatePct: number | null;
      nullDurationCount: number;
      totalAudioMinutes?: number;
      totalTextChars?: number;
      p50InferenceSecs?: number | null;
      p90InferenceSecs?: number | null;
    };
    shell: {
      totalEvents: number;
      failureCount?: number;
      failureRatePct: number | null;
      p50DurationMs?: number | null;
      p90DurationMs?: number | null;
      topBranches: Array<{ branch: string; count: number }>;
    };
    watcherMeta: Record<string, string>;
  };
  waitAndReturnLag: {
    windowDays: number;
    humanTurnsObserved: number;
    machineSessionsExcluded: number;
    completedWaitsCount: number;
    dedupedAgentWaitMinutes: number;
    p50AgentWaitSecs: number | null;
    p90AgentWaitSecs: number | null;
    returnLagsCount: number;
    dedupedReturnLagMinutes: number;
    returnLagMinutesPerDay: number;
    p50ReturnLagSecs: number | null;
    p90ReturnLagSecs: number | null;
  };
  reasoningWatchdog: {
    status: "alert" | "drift" | "healthy" | string;
    windowDays: number;
    config: {
      exists: boolean;
      path: string;
      model: string | null;
      reasoningEffort: string | null;
      reasoningSummary: string | null;
    };
    modelsCache: {
      exists: boolean;
      path: string;
      clientVersion: string | null;
      fetchedAt: string | null;
      mtimeUtc: string | null;
      modelsSummaryDrift: Array<{
        model: string;
        defaultReasoningSummary: string | null;
        supportsReasoningSummaries: boolean | null;
      }>;
      modelsSummaryDriftTotal?: number;
    };
    totals: {
      sessionsScanned: number;
      reasoningBlocks: number;
      withSummary: number;
      withEncrypted: number;
      summaryCoveragePct: number | null;
      encryptedRetentionPct: number | null;
    };
    byModelAndCli: ObservabilityWatchdogModelRow[];
    dailyCoverage: Array<{
      day: string;
      model: string;
      reasoningBlocks: number;
      withSummary: number;
      summaryCoveragePct: number | null;
    }>;
    alerts: ObservabilityWatchdogAlert[];
  };
  dailyCapture: {
    available: boolean;
    snapshot: string | null;
    capturedAtUtc?: string | null;
    filesCount?: number;
    totalBytes?: number;
    errors: number;
    permissionGaps: Array<{
      key?: string;
      source?: string;
      originPath?: string;
      reason?: string;
      error?: string;
    }>;
    missing: Array<Record<string, unknown>>;
  };
  warehouseActivity: {
    available: boolean;
    error?: string;
    dailyByProduct: Array<{
      day: string;
      product: string;
      events: number;
      sessions: number;
    }>;
    topModels: Array<{
      model: string;
      events: number;
      thinkingEvents: number;
    }>;
  };
  costIntelligence: {
    available: boolean;
    error?: string;
    rootsCount: number;
    totalDedupedCostUsd: number;
    openFindingsTotal: number;
    roots: Array<{
      rootId: string;
      label: string;
      repoName: string;
      launchCount: number;
      thinkingCount: number;
      dedupedCostUsd: number | null;
      providers: string[];
      latestTsUtc: string | null;
    }>;
  };
  frictionDetectors: ObservabilityFrictionDetector[];
}

export type EvidenceBucket =
  | "scoped_memory"
  | "versioned_skill"
  | "sft_demo"
  | "dpo_pair"
  | "rlvr_verifiable"
  | "eval_or_omit";

export interface StudioAdjudicationCandidate {
  itemId: string;
  sourceEventId: string;
  tsUtc: string | null;
  product: string;
  modelAfter: string;
  dataClass: string;
  promptPreview: string;
  recommendedBucket: EvidenceBucket;
  recommendedReason: string;
  validUntilUtc: string | null;
  decision3ABlocked: boolean;
  adjudicatedBucket: EvidenceBucket | null;
  adjudicationStatus: "pending" | "approved" | "rejected" | string;
  secretHits: string[];
  piiHits: string[];
}

export interface StudioAgentVersion {
  versionId: string;
  label: string;
  checkpointKind: "work_checkpoint" | "training_checkpoint" | "serving_artifact" | "agent_release" | string;
  baseModel: string;
  adapterPath: string;
  memoryBaselinePass: number | null;
  candidatePass: number | null;
  retentionGsm8k: number | null;
  evalPassed: boolean;
  tombstoneClean: boolean;
  status: "active" | "candidate" | "rolled_back" | "archived" | string;
  parentVersionId: string | null;
  lineageDataset: string;
  notes: string;
  createdAtUtc: string;
  updatedAtUtc: string;
  steps?: number | null;
  isSmokeRun?: boolean;
  deltaVsBaseline?: number | null;
  blockReasons?: string[];
}

export interface StudioCovenantCheckpoint {
  runId: string;
  runDir: string;
  weightsPath: string;
  weightsBytes: number;
  format: string;
  needsMlxLmBridge: boolean;
  model: string;
  loraRank: number | null;
  trainableParams: number | null;
  rewardMode: string | null;
  steps: number;
  lastMeanReward: number | null;
  lastBenchmarkPass: number | null;
  peakMemGb: number | null;
  gsm8kAccuracy: number | null;
  metrics: Array<{
    step: number | null;
    meanReward: number | null;
    meanBenchmarkPass: number | null;
    loss: number | null;
    kl: number | null;
    peakMemGb: number | null;
  }>;
}

export type LabelGrade = "confirmed" | "weak" | "none" | "excluded";
export type VerificationStatus = "proof_verified" | "proof_fixed_unverified" | "prose_claim_only";

export interface StudioCheckpointReplayRun {
  replayRunId: string;
  checkpointId: string;
  endpointUrl: string;
  modelName: string;
  sourceKind: string;
  dryRun?: boolean;
  truncateDisabled: boolean;
  shiftDisabled: boolean;
  casesTotal: number;
  casesOk: number;
  casesOverflow: number;
  casesError: number;
  houseStylePassRate: number | null;
  agreementRate: number | null;
  promptSha256List: string[];
  results: Array<Record<string, any>>;
  teamupCommand?: string;
  createdAtUtc: string;
}

export interface StudioOverviewResponse {
  ok: boolean;
  /** False, with `empty` true, before the local warehouse is built. Every other field is then absent. */
  warehouseReady?: boolean;
  empty?: boolean;
  generatedAtUtc: string;
  queryMs: number;
  manifest: Record<string, any>;
  tombstones: {
    outboundReady: boolean;
    stale: boolean;
    forgottenCount: number;
    excludedEventsCount: number;
  };
  labIsolation: {
    isolatedEnvReady: boolean;
    spawnAllowlistVerified?: boolean;
    envMode?: string;
    allowedEnvKeys?: string[];
    keptHostEnvKeys?: string[];
    strippedHostEnvCount?: number;
    liveSecretsStrippedCount: number;
    notReadyReasons?: string[];
    mlxBinaries: {
      mlxLora: boolean;
      mlxFuse: boolean;
      mlxServer: boolean;
    };
    mlxBinaryPaths?: {
      mlxLora: string | null;
      mlxFuse: string | null;
      mlxServer: string | null;
    };
    gpuLock: {
      locked: boolean;
      lockPath: string;
      holder: Record<string, any> | null;
    };
  };
  cloudSafeAudit: {
    available: boolean;
    scannedRows: number;
    secretHitRows: number;
    piiHitRows: number;
    cleanRows?: number;
    cleanPct?: number;
    topRules?: Array<{ rule: string; count: number }>;
  };
  reasoningSupply?: {
    available: boolean;
    totalThinkingEvents: number;
    totalLongPlaintext: number;
    totalOpaqueOnly: number;
    dualToolCorrections: number;
    byFamily: Array<{
      family: string;
      totalThinking: number;
      longPlaintext: number;
      opaqueOnly: number;
    }>;
  };
  evidenceBuckets: EvidenceBucket[];
  treatmentsSummary: {
    total: number;
    byBucket: Record<string, number>;
    byStatus: Record<string, number>;
  };
  revisionsSummary?: {
    totalRevisions: number;
    totalAssessments: number;
    totalRelations: number;
    recent: Array<Record<string, any>>;
  };
  adjudicationQueue: StudioAdjudicationCandidate[];
  replayCases?: Array<{
    itemId: string;
    tsUtc: string | null;
    product: string;
    promptPreview: string;
    hasRecordedCandidates: boolean;
  }>;
  defaultReplayItemId?: string | null;
  localModels: Array<{
    name: string;
    source: string;
    path: string;
    mlxReady: boolean;
    modelRole?: "llm_trainable" | "audio_ocr_utility" | string;
    roleLabel?: string;
  }>;
  recipes: Array<{
    id: string;
    name: string;
    provider: string;
    group?: "cloud_zdr" | "local_mlx" | string;
    mode: string;
    model: string;
    summary?: string;
    hardwareNote?: string;
    configPath: string;
    cliCommand: string;
    dataClass: string;
    available: boolean;
  }>;
  verifierPacks: Array<{
    id: string;
    name: string;
    category: string;
    path: string;
    verifierType: string;
    checks: string[];
    cliCommand: string;
    available: boolean;
  }>;
  evalRuns: Array<{
    runFile: string;
    evaluatedAtUtc: string | null;
    backend: string;
    model: string;
    adapterPath: string | null;
    retrieval: string;
    cloudSafeOnly: boolean;
    evaluatedCount: number;
    avgLatencySec: number | null;
    passRates: Record<string, number>;
  }>;
  checkpointReplays?: StudioCheckpointReplayRun[];
  covenantCheckpoints: StudioCovenantCheckpoint[];
  agentVersions: StudioAgentVersion[];
  activeRelease: {
    activeVersionId: string;
    previousVersionId: string | null;
    label: string;
    baseModel: string;
    adapterPath: string;
    promotedAtUtc: string;
    memoryPreserved: boolean;
    permissionsPreserved: boolean;
  } | null;
}

export interface StudioReplayResponse {
  ok: boolean;
  meta: {
    itemId: string;
    taskGroupId: string;
    tsUtc: string | null;
    product: string;
    modelAfter: string;
    dataClass: string;
  };
  systemPrompt: string;
  systemPromptChars: number;
  userPrompt: string;
  rawMessagesJson: Array<{ role: string; content: string }>;
  retrievalHits: Array<{
    tsUtc: string | null;
    product: string;
    bm25Score: number;
    promptPreview: string;
    replyPreview: string;
  }>;
  candidates: Array<{
    id: string;
    label: string;
    backend: string;
    model: string;
    adapterPath: string | null;
    output: string;
    isPreview?: boolean;
    previewMaxChars?: number | null;
    scores: Record<string, any>;
    latencySec: number | null;
  }>;
  outcomeHidden: boolean;
  historicalOutcome: string | null;
  historicalOutcomeScores: Record<string, any> | null;
  recommendedTreatment: {
    bucket: EvidenceBucket;
    reason: string;
    validUntilUtc: string | null;
    decision3ABlocked: boolean;
  };
  cloudSafeScreen: {
    dataClass: string;
    secretHits: string[];
    piiHits: string[];
    cloudSafeEligible: boolean;
  };
}

export interface RlvrOverviewResponse {
  ok: boolean;
  generatedAtUtc: string;
  queryMs: number;
  ed25519KeyFingerprint: string;
  tombstonesOutboundReady: boolean;
  backends: Array<{
    id: "tinker" | "prime_intellect" | "fireworks" | string;
    name: string;
    modes: string[];
    defaultModel: string;
    recommendedModels?: string[];
    retention: string;
    sdkPresent: boolean;
    notes?: string;
  }>;
  packages: Array<{
    packageId: string;
    createdAtUtc: string;
    packageDir: string;
    outboundCertified: boolean;
    totalScanned: number;
    totalWritten: number;
    counts: Record<string, number>;
    dropped: Record<string, number>;
    splitSetSha256: string;
  }>;
  capabilities: Array<{
    capabilityId: string;
    contractSha256: string;
    splitSetSha256: string;
    destination: string;
    retentionPolicy: string;
    budgetCapUsd: number;
    status: string;
    issuedAtUtc: string;
    expiresAtUtc: string;
    consumedAtUtc: string | null;
    signaturePreview: string;
  }>;
  stagedRuns: Array<{
    runId: string;
    capabilityId: string;
    mode: string;
    backend: string;
    baseModel: string;
    question: string;
    packageId: string;
    splitSetSha256: string;
    budgetCapUsd: number;
    steps: number;
    status: string;
    bundleDir: string;
    cliCommand: string;
    createdAtUtc: string;
  }>;
  rlvrCurves: Array<{
    runId: string;
    model: string;
    rewardMode: string | null;
    points: Array<{
      step: number | null;
      meanReward: number | null;
      meanBenchmarkPass: number | null;
      kl: number | null;
      loss: number | null;
      peakMemGb: number | null;
      rolloutSec: number | null;
      updateSec: number | null;
    }>;
  }>;
}

/* =====================================================================
 * LOGS HISTOGRAM: all-time provider series, untimed count, kind shares
 * ===================================================================== */

export type ProviderFamilyId = "claude" | "codex" | "gemini" | "hermes" | "other";

export type EventKindCategoryId =
  | "prompts"
  | "replies"
  | "reasoning"
  | "toolCalls"
  | "toolResults"
  | "system"
  | "meta";

export interface EventsHistogramResponse {
  /** False before the local warehouse is built. That answer carries none of the series below. */
  warehouseReady?: boolean;
  bucket: "week" | "month";
  kind: EventKindCategoryId | null;
  bucketStarts: string[];
  providers: Record<ProviderFamilyId, number[]>;
  providerTotals: Record<ProviderFamilyId, number>;
  maxBucketCount: number;
  untimed: { total: number; providers: Record<ProviderFamilyId, number> };
  kinds: Array<{ id: EventKindCategoryId; label: string; count: number }>;
  otherKinds: { count: number; values: Array<{ kind: string; role: string; count: number }> };
  totalEvents: number;
  firstTs: string | null;
  lastTs: string | null;
  cached: boolean;
  generatedAt: string;
  queryMs: number;
}

export interface LiveSessionTerminalInfo {
  adapter: string;
  adapterName: string;
  paneId: string;
  title: string;
  cwd: string;
  agent: string | null;
  agentState: string | null;
  focused: boolean;
  canPopOut: boolean;
}

export interface LiveSessionSummary {
  id: string;
  provider: ProviderFamilyId;
  product: string;
  sessionId: string;
  label: string;
  cwd: string;
  model: string;
  state: "live" | "recent" | "idle";
  lastTsUtc: string | null;
  ageSec: number;
  sizeBytes: number;
  lastKind: string;
  lastPreview: string;
  transcriptPath: string | null;
  terminal: LiveSessionTerminalInfo | null;
  teamupRootId: string | null;
}

export interface LiveSessionsResponse {
  ok: boolean;
  generatedAtUtc: string;
  windowMinutes: number;
  liveCount: number;
  total: number;
  sessions: LiveSessionSummary[];
  adapters: TerminalAdapterInfo[];
  queryMs: number;
}

export interface LiveSessionEvent {
  eventId: string;
  lineNo: number;
  tsUtc: string | null;
  role: string;
  kind: string;
  model: string;
  text: string;
  opaqueFields: TeamupOpaqueField[];
}

export interface LiveSessionTailResponse {
  ok: boolean;
  path: string;
  format: string;
  totalLines: number;
  nextLine: number;
  events: LiveSessionEvent[];
  queryMs: number;
}

export interface WatcherReturnDigestResponse {
  ok: boolean;
  generatedAtUtc: string;
  readyCount: number;
  readyTurns: Array<{
    id: string;
    provider: ProviderFamilyId;
    product: string;
    sessionId: string;
    label: string;
    model: string;
    waitingSec: number;
    lastPreview: string;
    teamupRootId: string | null;
    sortRule?: string;
    whoseTurn?: string;
    sortReason?: string;
    repetitionCount?: number;
    repetitions?: RepetitionNotice[];
  }>;
  continuingAutonomously?: Array<{
    id: string;
    provider: ProviderFamilyId;
    sessionId: string;
    label: string;
    model: string;
    sortRule: string;
    reason: string;
  }>;
  continuingCount?: number;
  repeatedFailures?: RepetitionNotice[];
  sortSummary?: {
    human: number;
    agent: number;
    nobody: number;
    repeatedFailureCount: number;
  };
  fiveQuestions?: {
    needsHumanActionNow: Array<Record<string, unknown>>;
    continuesAutonomously: Array<Record<string, unknown>>;
    repeatedFailures: RepetitionNotice[];
    recentShellFailuresCount: number;
    watcherStatus: string;
  };
  watcher: {
    available: boolean;
    status: string;
    lastHeartbeatUtc: string | null;
    counts: {
      focusIntervals: number;
      idleIntervals: number;
      voiceEvents: number;
      voiceNullDuration: number;
      voiceEmptyDrops: number;
      shellEvents: number;
      shellFailures: number;
      transientDrafts: number;
      rigTransitions: number;
    };
    attributedPanes: Array<{
      paneId: string;
      agent: string;
      cwd: string;
      intervals: number;
      minutes: number;
    }>;
    recentShellFailures: Array<{
      tsUtc: string;
      cwd: string;
      branch: string;
      exitCode: number;
      durationMs: number;
      command: string;
    }>;
  };
  queryMs: number;
}

export type PairVerdict =
  | "dpo_pair"
  | "rlvr_verifiable"
  | "scoped_memory"
  | "versioned_skill"
  | "eval_or_omit"
  | "drop";

export type FailureModeId =
  | ""
  | "ai_slop_taste"
  | "skipped_verification"
  | "overbuilt"
  | "missed_intent"
  | "wrong_facts"
  | "strong_judgment";

export interface PairGradeRecord {
  pairId: string;
  pairKind: "dpo" | "rlvr";
  product: string;
  sessionId: string;
  seq: number;
  verdict: PairVerdict;
  failureMode: FailureModeId;
  note: string;
  decision3ABlocked: boolean;
  dataClass: string;
  updatedAtUtc: string;
}

export interface MinedCorrectionPair {
  pairId: string;
  humanId: string;
  pairKind: "dpo";
  product: string;
  sessionId: string;
  seq: number;
  tsUtc: string | null;
  turnIndex: number;
  modality: string;
  modelBefore: string;
  modelAfter: string;
  toolCallsBefore?: number;
  toolCallsAfter: number;
  beforeSeqFrom?: number | null;
  beforeSeqTo?: number | null;
  afterSeqFrom?: number | null;
  afterSeqTo?: number | null;
  cwd: string;
  gitBranch: string;
  decision3ABlocked: boolean;
  dataClass: string;
  rejectedTurn: string;
  pushbackText: string;
  chosenTurn: string;
  inferredFailureMode: FailureModeId;
  candidateType?: "correction_episode" | "paired_dpo";
  informationSetConfounded?: boolean;
  track1LocalEligible?: boolean;
  track2ExternalEligible?: boolean;
  dpoEligible?: boolean;
  dpoPromotionRequires?: string | null;
  labelGrade?: LabelGrade;
  heardEventIds?: string[];
  grade: PairGradeRecord | null;
}

export interface MinedBehavioralSignal {
  pairId: string;
  humanId: string;
  pairKind: "signal";
  signalType: "interrupt" | "toolRejection" | "undo" | "feedback" | string;
  rule: string;
  candidateType: "behavioral_signal";
  informationSetConfounded: boolean;
  dpoEligible: boolean;
  labelGrade: LabelGrade;
  product: string;
  sessionId: string;
  seq: number;
  tsUtc: string | null;
  turnIndex: number;
  modality: string;
  modelBefore: string;
  modelAfter: string;
  toolCallsBefore?: number;
  toolCallsAfter: number;
  cwd: string;
  gitBranch: string;
  decision3ABlocked: boolean;
  dataClass: string;
  rejectedTurn: string;
  pushbackText: string;
  chosenTurn: string;
  inferredFailureMode: FailureModeId;
  heardEventIds: string[];
  grade: PairGradeRecord | null;
}

export interface MinedBoardIntervention {
  pairId: string;
  pairKind: "intervention";
  candidateType: "correction_episode";
  informationSetConfounded: boolean;
  track1LocalEligible?: boolean;
  track2ExternalEligible?: boolean;
  dpoEligible: boolean;
  labelGrade: LabelGrade;
  interventionId: string;
  boardRepo: string;
  runId: string;
  participantId: string;
  launchId: string;
  product: string;
  sessionId: string;
  seq: number;
  tsUtc: string | null;
  state: string;
  deliveryStage: string;
  targetMode: string;
  quotedExcerpt: string;
  correctionText: string;
  decision3ABlocked: boolean;
  dataClass: string;
  inferredFailureMode: FailureModeId;
  heardEventIds: string[];
  grade: PairGradeRecord | null;
}

export interface FindingProofJoin {
  findingPairId: string;
  boardRepo: string;
  thread: string;
  findingKey: string;
  state: string;
  revision: number;
  commitSha: string | null;
  proofCommand: string;
  proofCwd: string;
  checkOutputPreview: string;
  verificationStatus: VerificationStatus;
  proofExecutable: boolean;
}

export interface MinedRlvrTask {
  pairId: string;
  humanId: string;
  pairKind: "rlvr";
  sourceKind?: "duckdb_trajectory" | "board_finding";
  boardRepo?: string;
  thread?: string;
  findingKey?: string;
  severity?: string;
  state?: string;
  location?: string;
  commitSha?: string | null;
  revision?: number;
  proofCommand?: string;
  checkOutputPreview?: string;
  product: string;
  sessionId: string;
  seq: number;
  tsUtc: string | null;
  turnIndex: number;
  modelAfter: string;
  toolCallsAfter: number;
  cwd: string;
  gitBranch: string;
  decision3ABlocked: boolean;
  dataClass: string;
  promptText: string;
  verifiedReply: string;
  verifierHint: string;
  verificationStatus?: VerificationStatus;
  proofJoin?: FindingProofJoin | null;
  proofExecutable?: boolean;
  labelGrade?: LabelGrade;
  heardEventIds?: string[];
  grade: PairGradeRecord | null;
}

export interface StudioPageMeta {
  offset: number;
  limit: number;
  returned: number;
  filteredTotal: number;
  hasMore: boolean;
  nextOffset: number | null;
}

export interface StudioOpaqueBlobSummary {
  field: string;
  path: string;
  chars: number;
  byteCount: number;
  sha256: string;
}

export interface StudioEpisodeReasoning {
  seq: number;
  eventId: string;
  model: string;
  text: string;
  chars: number;
  opaqueBlobs: StudioOpaqueBlobSummary[];
  tsUtc: string | null;
  fidelity: string;
  thinkingDisplay: string | null;
  nonBoldChars: number;
  trainable: boolean;
  reason: string;
}

export interface StudioEpisodeToolResult {
  seq: number;
  eventId: string;
  callRef: string;
  parentNativeId: string;
  exitCode: number | null;
  isError: boolean;
  output: string;
  chars: number;
  tsUtc: string | null;
}

export interface StudioEpisodeToolCall {
  seq: number;
  eventId: string;
  callId: string;
  nativeId: string;
  toolName: string;
  target: string;
  targetFiles: string[];
  commandOrCode: string;
  rawArgs: string;
  isCheckCommand: boolean;
  tsUtc: string | null;
  result: StudioEpisodeToolResult | null;
}

export interface StudioEpisodeMessage {
  seq: number;
  eventId: string;
  model: string;
  phase: string | null;
  text: string;
  chars: number;
  thinkCloseCount: number;
  tsUtc: string | null;
}

export interface StudioEpisodeAttempt {
  eventCount: number;
  reasoning: StudioEpisodeReasoning[];
  toolCalls: StudioEpisodeToolCall[];
  orphanResults: StudioEpisodeToolResult[];
  assistantMessages: StudioEpisodeMessage[];
  checks: Array<{
    seq: number;
    toolName: string;
    command: string;
    exitCode: number | null;
    isError: boolean | null;
    status: string;
  }>;
  filesTouched: string[];
  readableReasoningCount: number;
  opaqueOnlyReasoningCount: number;
}

export interface StudioEpisodeTurnRef {
  humanId: string;
  seq: number;
  turnIndex: number;
  tsUtc: string | null;
  signal: string;
  modality: string;
  author: string;
  text: string;
}

export interface StudioToolDiff {
  attempt1ToolCount: number;
  attempt2ToolCount: number;
  attempt1Errors: number;
  attempt2Errors: number;
  addedToolSignatures: string[];
  removedToolSignatures: string[];
  sharedToolSignatures: string[];
  attempt1Files: string[];
  attempt2Files: string[];
  addedFiles: string[];
  removedFiles: string[];
  attempt1CheckStatus: string;
  attempt2CheckStatus: string;
  checkTransition: string;
}

export interface StudioTrainingSpan {
  role: string;
  component: string;
  seq: number;
  tokens: number;
  share: number;
  mass: number;
  perTokenWeight: number;
  supervised: boolean;
  preview: string;
  reason: string;
}

export interface StudioTrainingPreview {
  totalTokensEstimate: number;
  supervisedTokensEstimate: number;
  supervisedTokenPct: number;
  totalLossMass: number;
  componentMassPct: {
    toolCallsAndCode: number;
    reasoning: number;
    terminalAnswer: number;
  };
  enableThinkingMode: boolean;
  firstSupervisedToken: string;
  prematureThinkCloseGuard: string;
  proposedLabel: string;
  proposedReason: string;
  spans: StudioTrainingSpan[];
  omittedSpans: Array<{
    seq: number;
    kind: string;
    fidelity: string;
    tokens: number;
    reason: string;
  }>;
}

export interface StudioEpisodeInspection {
  ok: boolean;
  error?: string;
  humanId: string;
  product: string;
  sessionId: string;
  sessionTitle: string;
  cwd: string;
  gitBranch: string;
  modelBefore: string;
  modelAfter: string;
  seqBounds: {
    attempt1From: number;
    attempt1To: number;
    interventionSeq: number;
    attempt2From: number;
    attempt2To: number;
  };
  incitingPrompt: StudioEpisodeTurnRef | null;
  attempt1Prompt: StudioEpisodeTurnRef | null;
  attempt1: StudioEpisodeAttempt;
  intervention: StudioEpisodeTurnRef;
  attempt2: StudioEpisodeAttempt;
  nextHumanTurn: StudioEpisodeTurnRef | null;
  toolDiff: StudioToolDiff;
  trainingPreview: StudioTrainingPreview;
  queryMs?: number;
}

export interface StudioPairsResponse {
  ok: boolean;
  available: boolean;
  pagination?: {
    dpo: StudioPageMeta;
    signals: StudioPageMeta;
    rlvr: StudioPageMeta;
  };
  totals: {
    dpoPoolTotal: number;
    dpoNonAnthropicTotal: number;
    rlvrPoolTotal: number;
    rlvrNonAnthropicTotal: number;
    behavioralSignalsTotal?: number;
    behavioralSignalsByType?: Record<string, number>;
    boardInterventionsTotal?: number;
    verifiedFindingsTotal?: number;
    fixedFindingsTotal?: number;
    proofVerifiedRlvrCount?: number;
    unflaggedRoutineGrade?: LabelGrade;
    labelGrades?: LabelGrade[];
    gradedTotal: number;
    byVerdict: Record<string, number>;
    byFailureMode: Record<string, number>;
  };
  correctionPairs: MinedCorrectionPair[];
  behavioralSignals?: MinedBehavioralSignal[];
  boardInterventions?: MinedBoardIntervention[];
  rlvrTasks: MinedRlvrTask[];
  verifiedFindingTasks?: MinedRlvrTask[];
  queryMs: number;
}

export type WorkbenchCollectionId =
  | "sanity32"
  | "actionFirst"
  | "cappedReasoning"
  | "choiceHoldout150"
  | "covenantClose"
  | "custom";

export type WorkbenchTurnMode = "context" | "learn" | "recovery" | "excluded";

export interface WorkbenchCheck {
  id: string;
  label: string;
  passed: boolean;
  detail: string;
}

export interface WorkbenchToolCall {
  name: string;
  arguments: Record<string, unknown> | string;
}

export interface WorkbenchTurn {
  turnIndex: number;
  role: "user" | "assistant" | "tool";
  content: string;
  reasoning?: string;
  reasoningTier?: string | null;
  toolCalls?: WorkbenchToolCall[];
  mode: WorkbenchTurnMode;
  actionMass?: number;
  reasoningMass?: number;
  tokenCount?: number;
  firstTokenId?: number | null;
}

export interface WorkbenchLossSpan {
  turnIndex?: number;
  component: string;
  tier?: string | null;
  start?: number;
  end?: number;
  tokenCount?: number;
  mass?: number;
  share?: number;
  firstTokenId?: number | null;
}

export interface WorkbenchEvaluation {
  tokenizer: string;
  allPassed: boolean;
  checks: WorkbenchCheck[];
  tokenCount: number;
  supervisedTurns: number;
  firstSupervisedIdx?: number | null;
  firstSupervisedTokenId?: number | null;
  actionMass: number;
  reasoningMass: number;
  spans: WorkbenchLossSpan[];
  renderedText: string;
  tokenIdsPreview?: number[];
  weightsPreview?: number[];
}

export interface WorkbenchCollectionSummary {
  id: WorkbenchCollectionId;
  label: string;
  subtitle: string;
  count: number;
  splits?: Record<string, number>;
  kind: string;
}

export interface WorkbenchOverview {
  generatedAtUtc: string;
  collections: WorkbenchCollectionSummary[];
  editedOverlayCount: number;
  customTaskCount: number;
  manifest?: {
    invariants?: Record<string, unknown>;
    frozenSplitAudit?: Record<string, unknown>;
    dictatedCoverage?: Record<string, unknown>;
    sanity32Audit?: Record<string, unknown>;
    tokenizer?: string;
  } | null;
  runs?: {
    tinkerParity?: {
      available: boolean;
      baseModel?: string;
      baseHits?: number;
      tinkerHits?: number;
      localBaseHits?: number;
      localAdaptedHits?: number;
      passed19of20Gate?: boolean;
      wrappedModules?: number;
      checkpointPath?: string;
      elapsedSeconds?: number;
    };
    sanity32Overfit?: {
      available: boolean;
      baseModel?: string;
      rows?: number;
      totalTokens?: number;
      supervisedTokens?: number;
      initialEpochLoss?: number;
      finalEpochLoss?: number;
      passedTargetLoss?: boolean;
      lossHistory?: Array<{ epoch: number; meanLoss: number; elapsedSeconds?: number }>;
      checkpointPath?: string;
      elapsedSeconds?: number;
    };
  };
}

export interface WorkbenchTaskSummary {
  taskKey: string;
  collection: WorkbenchCollectionId;
  taskId: string;
  kind: "sft_trajectory" | "choice_eval" | "verifiable_env";
  title: string;
  bucket: string;
  split: string;
  product: string;
  modality?: string;
  tokenCount: number;
  supervisedTurns: number;
  actionMass: number;
  reasoningMass: number;
  hasVerifiedCheck?: boolean;
  hasRecovery?: boolean;
  hasEdits?: boolean;
  revisionNum?: number;
  allChecksPassed?: boolean;
  tsUtc?: string | null;
}

export interface WorkbenchTaskListResponse {
  collection: WorkbenchCollectionId;
  split: string;
  total: number;
  offset: number;
  limit: number;
  hasMore: boolean;
  bucketCounts: Record<string, number>;
  items: WorkbenchTaskSummary[];
}

export interface CovenantCloseDoc {
  docId: string;
  title: string;
  chars: number;
  content: string;
}

export interface WorkbenchRevision {
  revId: number;
  revisionNum: number;
  action: string;
  note?: string;
  createdAt: string;
}

export interface WorkbenchTaskDetail {
  status: number;
  taskKey: string;
  collection: WorkbenchCollectionId;
  taskId: string;
  kind: "sft_trajectory" | "choice_eval" | "verifiable_env";
  title: string;
  bucket: string;
  split: string;
  product: string;
  sessionId?: string;
  taskGroupId?: string;
  modality?: string;
  signal?: string;
  arm?: string;
  notes?: string;
  hasEdits: boolean;
  revisionNum?: number;
  revisions: WorkbenchRevision[];
  turns?: WorkbenchTurn[];
  evaluation?: WorkbenchEvaluation;
  covenant?: {
    taskId: string;
    companyName?: string;
    periodStart?: string;
    periodEnd?: string;
    difficulty?: string;
    family?: string;
    split?: string;
    instructionMd?: string;
    initialObservation?: string;
    documents: CovenantCloseDoc[];
    oracleActions: Array<{ name: string; arguments?: Record<string, unknown> }>;
    expectedSpec?: Record<string, unknown> | null;
  };
  checks: WorkbenchCheck[];
  allPassed: boolean;
  error?: string;
}

export interface WorkbenchVerifyResponse {
  allPassed: boolean;
  checks: WorkbenchCheck[];
  tokenizer?: string;
  tokenCount?: number;
  supervisedTurns?: number;
  firstSupervisedTokenId?: number | null;
  actionMass?: number;
  reasoningMass?: number;
  spans?: WorkbenchLossSpan[];
  renderedText?: string;
  tokenIdsPreview?: number[];
  weightsPreview?: number[];
  emptyScore?: number;
  goldScore?: number;
  xmlRoundTrip?: string;
  elapsedMs?: number;
  verificationReport?: Record<string, unknown> | null;
  error?: string;
}

export interface SkydiveAccountInfo {
  accountId: string;
  shortId: string;
  dbPath: string;
  bytes: number;
  mtimeUtc: string | null;
}

export interface SkydiveTransportLane {
  id: string;
  label: string;
  provenance: string;
  status: string;
  detail: string;
}

export type SkydiveTaskTone = "mint" | "periwinkle" | "coral" | "butter" | "carbon";

export interface SkydiveHistogramBucket {
  index: number;
  startTs: number;
  endTs: number;
  startUtc: string | null;
  label: string;
  mint: number;
  periwinkle: number;
  coral: number;
  butter: number;
  carbon: number;
  totalTasks: number;
  commands: number;
  items: number;
}

export interface SkydiveHistogram {
  window: string;
  bucketSec: number;
  startTs: number | null;
  endTs: number | null;
  maxLaneCount: number;
  laneTotals: Record<"mint" | "periwinkle" | "coral" | "butter", number>;
  buckets: SkydiveHistogramBucket[];
  timeTicks: Array<{ index: number; pct: number; label: string }>;
}

export interface SkydiveStatusResponse {
  ok: boolean;
  installed: boolean;
  activeAccount: string | null;
  accounts: SkydiveAccountInfo[];
  live: {
    running: boolean;
    writerPid?: number | null;
    confirmed?: boolean;
    lastActivityUtc?: string | null;
    ageSeconds?: number | null;
    revision?: number | null;
    nextTaskId?: number | null;
    rtcActive: boolean;
    rtcReservationId?: string | null;
    appBundlePresent?: boolean;
    appBundlePath?: string | null;
  };
  summary: {
    tasksTotal: number;
    tasksHidden: number;
    tasksVisible: number;
    tasksHiddenPct: number;
    tasksBySource: Record<string, number>;
    tasksByState: Record<string, number>;
    tasksByTheme?: Record<string, number>;
    tasksByTone?: Record<string, number>;
    tasksWithFriction?: number;
    tasksPaused?: number;
    tasksHeavy?: number;
    earliestTaskUtc: string | null;
    latestTaskUtc: string | null;
    historyTotal: number;
    historyByKind: Record<string, number>;
    historySealed: number;
    historyPlaintext: number;
    historyLinked: number;
    historyUnlinked: number;
    historyMultiTask: number;
    historyTaskLinks: number;
    tasksWithLinkedHistory: number;
    filesTotal: number;
    filesUnreferenced: number;
    earliestExpiresUtc: string | null;
    earliestHoursRemaining: number | null;
    expiringWithin24h: number;
    expiringWithin72h: number;
    expiredAlready: number;
    retentionBuckets: Record<string, number>;
  } | null;
  allAccountsExpiry?: {
    accountsChecked: number;
    minHoursRemaining: number | null;
    minExpiresUtc: string | null;
    minAccountId: string | null;
    secondaryExpiringWithin24h: Array<{
      accountId: string;
      shortId: string;
      expiringWithin24h: number;
      expiredAlready: number;
      earliestHoursRemaining: number | null;
      earliestExpiresUtc: string | null;
    }>;
  } | null;
  histogram?: SkydiveHistogram | null;
  preferences?: {
    launcherInput?: string | null;
    cursorSpeed?: string | null;
    nativeMic?: number | boolean | null;
    onboardingStep?: string | null;
    registeredAgentBundle?: string | null;
    launcherHistory?: string[];
  };
  tableCounts?: Record<string, number>;
  backup: {
    backedUp: boolean;
    latestSnapshot: {
      snapshot: string;
      capturedAtUtc: string | null;
      errors: number;
      verifiedInSealChain: boolean;
      coversTasksDb: boolean;
      coversSkysight: boolean;
      coversApprovals: boolean;
    } | null;
    recommendedCommand: string;
    lakeDir: string;
  };
  permissionsSummary: {
    approvedAppsCount: number;
    messagesReadAllowAll: boolean;
    messagesSendAllowAll: boolean;
    messagesReadPolicy?: string | null;
    blocklistCount?: number;
    skysightEvents: number;
    skysightSuppressed: number;
    observedAppsCount?: number;
    observedAndApprovedCount?: number;
  };
  transport: {
    loggerRunning: boolean;
    baseUrl: string | null;
    chatgptBaseUrl: string | null;
    openaiBaseUrl: string | null;
    ephemeralPort?: boolean;
    transportCaveat?: string;
    requestsCaptured: number;
    skydiveMatchesCaptured: number;
    lastMatchingRequestUtc: string | null;
    endpointCounts: Record<string, number>;
    tlsVerificationIntact: boolean;
    lanes: SkydiveTransportLane[];
    setupSnippets: {
      openaiApi: string;
      codexChatgpt: string;
    } | null;
  };
  coverageAudit: {
    hiddenTasksCount: number;
    hiddenTasksPct: number;
    expiring7dCount: number;
    expiring30dCount: number;
    earliestExpiresUtc: string | null;
    skysightSuppressedCount: number;
    sealedOpaqueRecordsCount: number;
    sealedOpaquePreservedVerbatim: boolean;
    plaintextUserTextCount: number;
    unlinkedHistoryCount: number;
    tlsVerificationIntact: boolean;
    invariantsIntact: boolean;
  } | null;
}

export interface SkydiveTaskItem {
  id: number;
  title: string;
  request: string;
  source: string;
  state: string;
  hidden: boolean;
  reason: string;
  createdUtc: string | null;
  activatedUtc: string | null;
  deactivatedUtc: string | null;
  changedUtc: string | null;
  durationSec: number | null;
  wireBytes: number;
  rawSha256: string;
  locator: string;
  provenance: string;
  linkedHistoryCount: number;
  reasoningCount: number;
  commandCount: number;
  commandResultCount: number;
  userTextCount: number;
  fileCount: number;
  earliestExpiresUtc: string | null;
  created?: number | null;
  theme?: string;
  frictionFlags?: string[];
  hasFriction?: boolean;
  tone?: SkydiveTaskTone;
}

export interface SkydiveHistoryItem {
  id: string;
  kind: string;
  createdUtc: string | null;
  expiresUtc: string | null;
  hoursRemaining?: number | null;
  ttlHours: number | null;
  revision: number;
  taskIds: number[];
  sealed: boolean;
  textPreview: string | null;
  textTruncated?: boolean;
  textFullChars?: number;
  ciphertextBytes: number;
  ciphertextSha256: string | null;
  rawSha256: string;
  locator: string;
  provenance: string;
}

export interface SkydiveFileItem {
  id: string;
  ownerTaskId: number | null;
  revision: number;
  wireBytes: number;
  taskRefs: number[];
  itemRefs: string[];
  ciphertextChars: number;
  ciphertextBytes?: number;
  ciphertextEncoding?: string;
  ciphertextSha256: string | null;
  locator: string;
}

export interface SkydiveRecordDetail {
  ok: boolean;
  recordKind: string;
  recordId: string;
  accountId?: string;
  kind?: string;
  createdUtc?: string | null;
  expiresUtc?: string | null;
  revision?: number;
  provenance: string;
  locator: string;
  sealed?: boolean;
  ciphertext?: string | null;
  ciphertextSha256?: string | null;
  ciphertextBytes?: number;
  ciphertextEncoding?: string;
  rawSha256?: string;
  rawBytes?: number;
  wireBytes?: number;
  taskRefs?: number[];
  itemRefs?: string[];
  parsed?: Record<string, unknown> | null;
  rawJson?: string;
}

export interface SkydiveExposureResponse {
  ok: boolean;
  provenanceNote: string;
  permissions: {
    approvedAppsCount: number;
    approvedApps: Array<{
      bundleId: string;
      observedInSkysight: boolean;
      observedEvents: number;
      blockedInSkysight?: boolean;
      displayName: string;
    }>;
    messagesRead: Record<string, unknown>;
    messagesSend: Record<string, unknown>;
    messagesReadAllowAll: boolean;
    messagesSendAllowAll: boolean;
    observationRules: {
      defaultApplicationBehavior?: string | null;
      defaultURLBehavior?: string | null;
      allowlist: Array<Record<string, unknown>>;
      blocklist: Array<Record<string, unknown>>;
    };
    preferences: {
      launcherInput?: string | null;
      cursorSpeed?: string | null;
      nativeMic?: number | boolean | null;
      onboardingStep?: string | null;
      registeredAgentBundle?: string | null;
      launcherHistory?: string[];
    };
    errors: string[];
  };
  skysight: {
    segmentsCount: number;
    oldestSegment: string | null;
    newestSegment: string | null;
    totalEvents: number;
    suppressedEvents: number;
    totalBytes: number;
    eventsPredatingFirstSkydiveTask: number;
    byKind: Record<string, number>;
    observedAppsCount: number;
    observedAndApprovedCount: number;
    observedApps: Array<{
      bundleId: string;
      name: string;
      events: number;
      approvedForControl: boolean;
      blockedInSkysight?: boolean;
      lastSeenUtc: string | null;
      topKind: string;
    }>;
    recentEvents: Array<{
      recordId: string;
      segmentId: string;
      lineNo: number;
      byteOffset: number;
      timestampUtc: string | null;
      kind: string;
      appName: string;
      bundleId: string;
      approvedForControl: boolean;
      windowTitle: string;
      url: string;
      targetSummary: string;
      provenance: string;
    }>;
  };
  localInputStats: {
    hoursCount: number;
    totals: Record<string, number>;
    hourly: Array<{
      localHour: string;
      metrics: Record<string, number>;
    }>;
  };
}
