import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { AnimatePresence, motion } from "motion/react";
import { CheckCircle2, Undo2 } from "lucide-react";
import {
  batchRestoreNotes,
  batchSaveNotes,
  buildEventFilterQuery,
  buildMessageFilterQuery,
  fetchEventDetail,
  fetchEvents,
  fetchEventsHistogram,
  fetchMessages,
  fetchMeta,
  fetchSession,
  fetchSessions,
  refreshActionToken,
  saveNote,
} from "./api";
import {
  cycleAtelierGlassPreset,
  postAtelierGlassAction,
  readInitialAtelierGlassState,
  resolveTheme,
  storeAppearance,
  subscribeAtelierGlassState,
  type AtelierAppearance,
  type AtelierGlassState,
} from "./glassBridge";
import { BatchBar } from "./components/BatchBar";
import { DataTable } from "./components/DataTable";
import { ErrorBoundary } from "./components/ErrorBoundary";
import { FilterRail } from "./components/FilterRail";
import { HotkeyModal } from "./components/HotkeyModal";
import { LiveSessionsView } from "./components/LiveSessionsView";
import { SkydiveMonitor } from "./components/SkydiveMonitor";
import { NewTeamupView } from "./components/NewTeamupView";
import { ObservabilityView } from "./components/ObservabilityView";
import { buildPresetFilters, PresetDef } from "./components/ProductDock";
import { RapidTriage } from "./components/RapidTriage";
import { SessionReconstructor } from "./components/SessionReconstructor";
import { QuickDock, Sidebar, Toolbar } from "./components/Shell";
import { SpecimenDrawer } from "./components/SpecimenDrawer";
import { StudioView } from "./components/StudioView";
import { TeamupReplayView } from "./components/TeamupReplayView";
import { BrandSystemModal } from "./components/TenFourBrand";
import { TooltipHost } from "./components/Tooltip";
import { VaultIntegrityView } from "./components/VaultIntegrityView";
import type {
  AuthorOverride,
  BatchNotePatch,
  CorpusMeta,
  CurationStatus,
  EventDetailResponse,
  EventsHistogramResponse,
  FilterState,
  MessageRow,
  NotePatchPayload,
  NotesSummary,
  RawEventRow,
  SessionReconstructResponse,
  SessionRow,
  UndoEntry,
  UserNote,
  ViewMode,
} from "./types";
import { INITIAL_FILTERS } from "./types";

interface ToastState {
  msg: string;
  undoable: boolean;
}

export const App: React.FC = () => {
  const initialGlass = useMemo(() => readInitialAtelierGlassState(), []);
  const [glassState, setGlassState] = useState<AtelierGlassState>(initialGlass);
  const theme = glassState.theme;
  const appearance = glassState.appearance;
  const [showLabels, setShowLabels] = useState(false);
  const [mode, setMode] = useState<ViewMode>(() => {
    try {
      const m = new URLSearchParams(window.location.search).get("mode");
      if (m === "live") return "live";
      if (m === "skydive") return "skydive";
      if (m === "new-teamup" || m === "newTeamup" || m === "newChat") return "newTeamup";
      if (m === "logs") return "events";
      if (m === "history") return "sessions";
      if (m === "prompts") return "messages";
      if (m === "runs") return "teamups";
      if (m === "activity") return "observability";
      if (m === "training") return "studio";
      if (m === "backups") return "vault";
      if (
        m === "sessions" ||
        m === "messages" ||
        m === "events" ||
        m === "teamups" ||
        m === "vault" ||
        m === "observability" ||
        m === "studio"
      ) {
        return m;
      }
    } catch {
      // Ignore query parse issues
    }
    return "sessions";
  });
  const [prevListMode, setPrevListMode] = useState<"sessions" | "messages" | "events">("sessions");
  const [selectedTeamupRootId, setSelectedTeamupRootId] = useState<string | null>(null);
  const [selectedLivePaneId, setSelectedLivePaneId] = useState<string | null>(null);
  const [liveSessionsCount, setLiveSessionsCount] = useState<number | null>(null);
  const [skydiveActive, setSkydiveActive] = useState<boolean | null>(null);
  const [teamupsCount, setTeamupsCount] = useState<number | null>(null);
  const [integrityHealthy, setIntegrityHealthy] = useState<boolean | null>(null);
  const [watchdogAlert, setWatchdogAlert] = useState<boolean | null>(null);
  const [filters, setFilters] = useState<FilterState>(INITIAL_FILTERS);
  const [activePresetId, setActivePresetId] = useState<string | null>(null);
  const [filtersOpen, setFiltersOpen] = useState(false);
  const [brandSheetOpen, setBrandSheetOpen] = useState(false);
  const [hotkeysOpen, setHotkeysOpen] = useState(false);
  const [triageOpen, setTriageOpen] = useState(false);
  const [autoAdvance, setAutoAdvance] = useState(true);
  const pendingEdgeRef = useRef<"first" | "last" | null>(null);
  const [histograms, setHistograms] = useState<Record<string, EventsHistogramResponse>>({});
  const [histogramErrors, setHistogramErrors] = useState<Record<string, string | null>>({});
  const [chatSeed, setChatSeed] = useState<{
    text: string;
    recipients: string[];
    nonce: number;
    autoSend?: boolean;
    note?: string;
  } | null>(null);

  const [toast, setToast] = useState<ToastState | null>(null);
  const toastTimerRef = useRef<number | null>(null);

  const [meta, setMeta] = useState<CorpusMeta | null>(null);
  const [metaRefreshing, setMetaRefreshing] = useState(false);
  const [listRefreshNonce, setListRefreshNonce] = useState(0);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [queryMs, setQueryMs] = useState<number | null>(null);

  const [total, setTotal] = useState(0);
  const [sessions, setSessions] = useState<SessionRow[]>([]);
  const [messages, setMessages] = useState<MessageRow[]>([]);
  const [events, setEvents] = useState<RawEventRow[]>([]);
  const [focusedIdx, setFocusedIdx] = useState(-1);

  // Batch selection & undo state
  const [selectedIds, setSelectedIds] = useState<Set<string>>(() => new Set());
  const [lastSelectedIdx, setLastSelectedIdx] = useState<number | null>(null);
  const [selectAllMatching, setSelectAllMatching] = useState(false);
  const [batchBusy, setBatchBusy] = useState(false);
  const [undoStack, setUndoStack] = useState<UndoEntry[]>([]);

  const [activeSessionRef, setActiveSessionRef] = useState<{
    product: string;
    sessionId: string;
    offset: number | null;
    focusSeq: number | null;
  } | null>(null);
  const [sessionData, setSessionData] = useState<SessionReconstructResponse | null>(null);
  const [sessionLoading, setSessionLoading] = useState(false);
  const [sessionError, setSessionError] = useState<string | null>(null);

  const [inspectedEventId, setInspectedEventId] = useState<string | null>(null);
  const [eventDetail, setEventDetail] = useState<EventDetailResponse | null>(null);
  const [eventLoading, setEventLoading] = useState(false);
  const [eventError, setEventError] = useState<string | null>(null);

  const searchInputRef = useRef<HTMLInputElement | null>(null);
  const dockInputRef = useRef<HTMLInputElement | null>(null);

  // The native shell owns appearance there; it sends the resolved theme with every change.
  useEffect(() => subscribeAtelierGlassState((next) => setGlassState(next)), []);

  useEffect(() => {
    const root = document.documentElement;
    root.setAttribute("data-theme", theme);
    root.style.colorScheme = theme;
    root.classList.toggle("is-native", glassState.native);
    root.setAttribute("data-glass-preset", glassState.preset);
  }, [theme, glassState.native, glassState.preset]);

  // Auto follows the system appearance while it is selected.
  useEffect(() => {
    if (glassState.native || appearance !== "auto") return;
    const mq = window.matchMedia("(prefers-color-scheme: dark)");
    const onChange = () =>
      setGlassState((prev) =>
        prev.appearance === "auto" ? { ...prev, theme: mq.matches ? "dark" : "light" } : prev
      );
    mq.addEventListener("change", onChange);
    return () => mq.removeEventListener("change", onChange);
  }, [glassState.native, appearance]);

  const setAppearance = useCallback(
    (next: AtelierAppearance) => {
      setGlassState((prev) => ({ ...prev, appearance: next, theme: resolveTheme(next) }));
      if (glassState.native) {
        postAtelierGlassAction({ action: "setAppearance", appearance: next });
      } else {
        storeAppearance(next);
      }
    },
    [glassState.native]
  );

  const handleCycleGlassPreset = useCallback(() => {
    if (glassState.native) {
      postAtelierGlassAction({ action: "cyclePreset" });
    } else {
      setGlassState((prev) => ({ ...prev, preset: cycleAtelierGlassPreset(prev.preset) }));
    }
  }, [glassState.native]);

  const showToast = useCallback((msg: string, undoable = false) => {
    setToast({ msg, undoable });
    if (toastTimerRef.current !== null) window.clearTimeout(toastTimerRef.current);
    toastTimerRef.current = window.setTimeout(() => {
      setToast(null);
      toastTimerRef.current = null;
    }, undoable ? 5000 : 2800);
  }, []);

  const clearSelection = useCallback(() => {
    setSelectedIds(new Set());
    setLastSelectedIdx(null);
    setSelectAllMatching(false);
  }, []);

  useEffect(() => {
    const ac = new AbortController();
    fetchMeta(ac.signal)
      .then((m) => {
        setMeta(m);
        setQueryMs(m.queryMs);
        if (m.warehouseReady === false) {
          const explicitMode = new URLSearchParams(window.location.search).get("mode");
          if (!explicitMode) {
            setMode("skydive");
          }
        }
      })
      .catch((e) => {
        if (e.name !== "AbortError") setError(String(e));
      });
    return () => ac.abort();
  }, []);

  const refreshMeta = useCallback(async () => {
    setMetaRefreshing(true);
    try {
      const [m] = await Promise.all([fetchMeta(undefined, true), refreshActionToken().catch(() => "")]);
      setMeta(m);
      setQueryMs(m.queryMs);
      if (m.warehouseReady !== false) {
        setHistograms({});
        setHistogramErrors({});
        setHistogramRetryNonce((n) => n + 1);
        setListRefreshNonce((n) => n + 1);
      }
      return m;
    } catch (e) {
      if ((e as Error).name !== "AbortError") setError(String(e));
      return null;
    } finally {
      setMetaRefreshing(false);
    }
  }, []);

  const updateFilters = useCallback(
    (patch: Partial<FilterState>) => {
      setActivePresetId(null);
      setFilters((prev) => ({ ...prev, ...patch }));
      if (!triageOpen) {
        setFocusedIdx(-1);
      }
      clearSelection();
    },
    [clearSelection, triageOpen]
  );

  const switchMode = useCallback(
    (next: ViewMode) => {
      if (next !== "messages" && next !== "events") {
        setTriageOpen(false);
      }
      if (
        next === "live" ||
        next === "skydive" ||
        next === "newTeamup" ||
        next === "teamups" ||
        next === "vault" ||
        next === "observability" ||
        next === "studio"
      ) {
        setFiltersOpen(false);
      }
      clearSelection();
      if (next === "sessions" || next === "messages" || next === "events") {
        setPrevListMode(next);
        setFilters((prev) => ({
          ...prev,
          offset: 0,
          sort:
            next === "sessions"
              ? "last_ts_desc"
              : next === "messages"
              ? prev.q && prev.searchMode === "fts"
                ? "relevance"
                : "ts_desc"
              : "ts_desc",
        }));
        setFocusedIdx(triageOpen ? 0 : -1);
      }
      setMode(next);
    },
    [clearSelection, triageOpen]
  );

  const openTeamupRoot = useCallback(
    (rootId?: string | null) => {
      setSelectedTeamupRootId(rootId || null);
      switchMode("teamups");
    },
    [switchMode]
  );

  const handleToggleTriage = useCallback(() => {
    setTriageOpen((prev) => {
      if (prev) return false;
      if (mode !== "messages" && mode !== "events") {
        setPrevListMode("messages");
        setMode("messages");
        setFilters((f) => ({
          ...f,
          offset: 0,
          sort: f.q && f.searchMode === "fts" ? "relevance" : "ts_desc",
        }));
        setFocusedIdx(0);
      } else {
        setFocusedIdx((idx) => (idx >= 0 ? idx : 0));
      }
      return true;
    });
  }, [mode]);

  const handleApplyPreset = useCallback(
    (preset: PresetDef) => {
      clearSelection();
      setActivePresetId((cur) => {
        if (cur === preset.id) {
          setFilters({
            ...INITIAL_FILTERS,
            sort: preset.mode === "sessions" ? "last_ts_desc" : "ts_desc",
          });
          return null;
        }
        if (
          preset.mode === "sessions" ||
          preset.mode === "messages" ||
          preset.mode === "events"
        ) {
          setPrevListMode(preset.mode);
        }
        if (preset.mode === "sessions") {
          setTriageOpen(false);
        }
        setMode(preset.mode);
        setFilters(buildPresetFilters(preset));
        return preset.id;
      });
      setFocusedIdx(triageOpen ? 0 : -1);
    },
    [clearSelection, triageOpen]
  );

  const handleReset = useCallback(() => {
    setActivePresetId(null);
    clearSelection();
    setFilters({
      ...INITIAL_FILTERS,
      sort: mode === "sessions" ? "last_ts_desc" : "ts_desc",
    });
    setFocusedIdx(triageOpen ? 0 : -1);
  }, [mode, clearSelection, triageOpen]);

  // Debounced data fetch
  useEffect(() => {
    if (
      mode === "skydive" ||
      mode === "reconstruct" ||
      mode === "newTeamup" ||
      mode === "teamups" ||
      mode === "vault" ||
      mode === "observability" ||
      mode === "studio"
    )
      return;
    const ac = new AbortController();
    const timer = window.setTimeout(
      () => {
        setLoading(true);
        setError(null);
        const req =
          mode === "sessions"
            ? fetchSessions(filters, ac.signal).then((r) => {
                setSessions(r.items);
                setTotal(r.total);
                setQueryMs(r.queryMs);
              })
            : mode === "messages"
            ? fetchMessages(filters, ac.signal).then((r) => {
                setMessages(r.items);
                setTotal(r.total);
                setQueryMs(r.queryMs);
                if (pendingEdgeRef.current === "first") {
                  setFocusedIdx(0);
                  pendingEdgeRef.current = null;
                } else if (pendingEdgeRef.current === "last") {
                  setFocusedIdx(Math.max(0, r.items.length - 1));
                  pendingEdgeRef.current = null;
                }
              })
            : fetchEvents(filters, ac.signal).then((r) => {
                setEvents(r.items);
                setTotal(r.total);
                setQueryMs(r.queryMs);
                if (pendingEdgeRef.current === "first") {
                  setFocusedIdx(0);
                  pendingEdgeRef.current = null;
                } else if (pendingEdgeRef.current === "last") {
                  setFocusedIdx(Math.max(0, r.items.length - 1));
                  pendingEdgeRef.current = null;
                }
              });

        req
          .catch((e) => {
            if (e.name !== "AbortError") setError(String(e));
          })
          .finally(() => {
            if (!ac.signal.aborted) setLoading(false);
          });
      },
      filters.q || filters.tool || filters.sessionId ? 140 : 0
    );
    return () => {
      window.clearTimeout(timer);
      ac.abort();
    };
  }, [mode, filters, listRefreshNonce]);

  // All-time histogram aligned to the active table population (events, human_messages, or all_decisions).
  const histogramScope: "events" | "human_messages" | "all_decisions" =
    mode === "messages"
      ? filters.scope === "all_decisions"
        ? "all_decisions"
        : "human_messages"
      : "events";
  const histogramKey = histogramScope;
  const isListMode = mode === "sessions" || mode === "messages" || mode === "events";
  const [histogramRetryNonce, setHistogramRetryNonce] = useState(0);
  const handleRetryHistogram = useCallback(() => {
    setHistogramErrors((prev) => ({ ...prev, [histogramKey]: null }));
    setHistogramRetryNonce((n) => n + 1);
  }, [histogramKey]);

  useEffect(() => {
    if (!isListMode || histograms[histogramKey]) return;
    const ac = new AbortController();
    setHistogramErrors((prev) => ({ ...prev, [histogramKey]: null }));
    fetchEventsHistogram("week", null, ac.signal, histogramScope)
      .then((h) => {
        // Before the warehouse is built the answer has no per-provider series, and the chart cannot draw it.
        if (h.warehouseReady === false || !h.providers) return;
        setHistograms((prev) => ({ ...prev, [histogramKey]: h }));
      })
      .catch((e) => {
        if (e.name !== "AbortError") {
          setHistogramErrors((prev) => ({ ...prev, [histogramKey]: String(e) }));
        }
      });
    return () => ac.abort();
  }, [isListMode, histogramKey, histogramScope, histograms, histogramRetryNonce]);

  // Reconstructed session fetch
  useEffect(() => {
    if (!activeSessionRef) return;
    const ac = new AbortController();
    setSessionLoading(true);
    setSessionError(null);
    fetchSession(
      activeSessionRef.product,
      activeSessionRef.sessionId,
      activeSessionRef.offset,
      600,
      activeSessionRef.focusSeq,
      ac.signal
    )
      .then((res) => {
        setSessionData(res);
        setQueryMs(res.queryMs);
      })
      .catch((e) => {
        if (e.name !== "AbortError") setSessionError(String(e));
      })
      .finally(() => {
        if (!ac.signal.aborted) setSessionLoading(false);
      });
    return () => ac.abort();
  }, [activeSessionRef]);

  // Event specimen detail fetch
  useEffect(() => {
    if (!inspectedEventId) {
      setEventDetail(null);
      return;
    }
    const ac = new AbortController();
    setEventDetail(null);
    setEventLoading(true);
    setEventError(null);
    fetchEventDetail(inspectedEventId, ac.signal)
      .then((res) => {
        setEventDetail(res);
        setQueryMs(res.queryMs);
      })
      .catch((e) => {
        if (e.name !== "AbortError") setEventError(String(e));
      })
      .finally(() => {
        if (!ac.signal.aborted) setEventLoading(false);
      });
    return () => ac.abort();
  }, [inspectedEventId]);

  const openSession = useCallback(
    (product: string, sessionId: string, focusSeq?: number) => {
      setTriageOpen(false);
      clearSelection();
      setActiveSessionRef({
        product,
        sessionId,
        offset: focusSeq != null ? null : 0,
        focusSeq: focusSeq ?? null,
      });
      if (window.innerWidth <= 960) {
        setInspectedEventId(null);
      }
      setMode("reconstruct");
    },
    [clearSelection]
  );

  // Unified local-state sync for single, batch, and undo updates
  const applyNotesMap = useCallback(
    (notesById: Record<string, UserNote | null>, summary: NotesSummary) => {
      setMeta((prev) => (prev ? { ...prev, notesSummary: summary } : prev));
      setEventDetail((prev) => {
        if (!prev) return prev;
        if (Object.prototype.hasOwnProperty.call(notesById, prev.event.eventId)) {
          return { ...prev, note: notesById[prev.event.eventId] };
        }
        return prev;
      });
      setMessages((prev) =>
        prev.map((m) =>
          Object.prototype.hasOwnProperty.call(notesById, m.id) ? { ...m, note: notesById[m.id] } : m
        )
      );
      setEvents((prev) =>
        prev.map((ev) =>
          Object.prototype.hasOwnProperty.call(notesById, ev.eventId)
            ? { ...ev, note: notesById[ev.eventId] }
            : ev
        )
      );
      setSessionData((prev) =>
        prev
          ? {
              ...prev,
              events: prev.events.map((ev) =>
                Object.prototype.hasOwnProperty.call(notesById, ev.eventId)
                  ? { ...ev, note: notesById[ev.eventId] }
                  : ev
              ),
            }
          : prev
      );
    },
    []
  );

  const handleNoteSaved = useCallback(
    (saved: UserNote & { deleted?: boolean }, summary: NotesSummary) => {
      applyNotesMap({ [saved.targetId]: saved.deleted ? null : saved }, summary);
    },
    [applyNotesMap]
  );

  const pushUndo = useCallback((entry: UndoEntry) => {
    setUndoStack((prev) => [...prev.slice(-29), entry]);
  }, []);

  const handleQuickPatch = useCallback(
    async (patch: NotePatchPayload, toastLabel: string) => {
      try {
        const res = await saveNote({ ...patch, merge: true });
        handleNoteSaved(res.note, res.notesSummary);
        if (res.previousState !== undefined) {
          pushUndo({
            label: toastLabel,
            targetType: patch.targetType,
            previousStates: { [patch.targetId]: res.previousState ?? null },
          });
        }
        showToast(toastLabel, true);
      } catch (e) {
        showToast(`Save failed: ${String(e)}`);
      }
    },
    [handleNoteSaved, pushUndo, showToast]
  );

  const handleStepNext = useCallback(() => {
    const len = mode === "messages" ? messages.length : mode === "events" ? events.length : sessions.length;
    if (len === 0) return;
    if (focusedIdx < len - 1) {
      setFocusedIdx((i) => Math.min(len - 1, Math.max(0, i + 1)));
    } else if (filters.offset + filters.limit < total) {
      pendingEdgeRef.current = "first";
      setFilters((prev) => ({ ...prev, offset: prev.offset + prev.limit }));
    }
  }, [mode, messages.length, events.length, sessions.length, focusedIdx, filters.offset, filters.limit, total]);

  const handleStepPrev = useCallback(() => {
    if (focusedIdx > 0) {
      setFocusedIdx((i) => Math.max(0, i - 1));
    } else if (filters.offset > 0) {
      pendingEdgeRef.current = "last";
      setFilters((prev) => ({ ...prev, offset: Math.max(0, prev.offset - prev.limit) }));
    }
  }, [focusedIdx, filters.offset, filters.limit]);

  const handlePatchAndAdvance = useCallback(
    async (patch: NotePatchPayload, toastLabel: string, shouldAdvance: boolean) => {
      await handleQuickPatch(patch, toastLabel);
      if (shouldAdvance) {
        handleStepNext();
      }
    },
    [handleQuickPatch, handleStepNext]
  );

  // Selection helpers (click + Shift+Click range + page + all matching)
  const visibleSelectableIds = useMemo(() => {
    if (mode === "messages") return messages.map((m) => m.id);
    if (mode === "events") return events.map((e) => e.eventId);
    if (mode === "reconstruct" && sessionData) {
      return sessionData.events.map((e) => e.eventId);
    }
    return [];
  }, [mode, messages, events, sessionData]);

  const handleToggleSelectItem = useCallback(
    (id: string, idx: number, shiftKey: boolean) => {
      setSelectAllMatching(false);
      setSelectedIds((prev) => {
        const next = new Set(prev);
        if (shiftKey && lastSelectedIdx !== null && visibleSelectableIds.length > 0) {
          const start = Math.max(0, Math.min(lastSelectedIdx, idx));
          const end = Math.min(visibleSelectableIds.length - 1, Math.max(lastSelectedIdx, idx));
          for (let i = start; i <= end; i++) {
            const rid = visibleSelectableIds[i];
            if (rid) next.add(rid);
          }
        } else if (next.has(id)) {
          next.delete(id);
        } else {
          next.add(id);
        }
        return next;
      });
      setLastSelectedIdx(idx);
    },
    [lastSelectedIdx, visibleSelectableIds]
  );

  const handleToggleSelectById = useCallback((id: string) => {
    setSelectAllMatching(false);
    setSelectedIds((prev) => {
      const next = new Set(prev);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  }, []);

  const handleSelectPage = useCallback(() => {
    setSelectAllMatching(false);
    setSelectedIds(new Set(visibleSelectableIds));
    setLastSelectedIdx(visibleSelectableIds.length ? visibleSelectableIds.length - 1 : null);
  }, [visibleSelectableIds]);

  const handleSelectSessionUserTurns = useCallback((ids: string[]) => {
    setSelectAllMatching(false);
    setSelectedIds(new Set(ids));
    setLastSelectedIdx(null);
  }, []);

  const handleBatchApply = useCallback(
    async (patch: BatchNotePatch, label: string) => {
      if (batchBusy) return;
      if (!selectAllMatching && selectedIds.size === 0) return;
      setBatchBusy(true);
      try {
        const payload =
          selectAllMatching && (mode === "messages" || mode === "events")
            ? {
                ...patch,
                targetType: "event" as const,
                applyToFilter: true,
                filterMode: mode,
                filterQuery:
                  mode === "messages"
                    ? buildMessageFilterQuery(filters)
                    : buildEventFilterQuery(filters),
                maxItems: 5000,
              }
            : {
                ...patch,
                targetType: "event" as const,
                targetIds: Array.from(selectedIds),
              };
        const res = await batchSaveNotes(payload);
        applyNotesMap(res.notesById, res.notesSummary);
        if (Object.keys(res.previousStates).length > 0) {
          pushUndo({
            label: `${label} (${res.updatedCount.toLocaleString("en-US")})`,
            targetType: "event",
            previousStates: res.previousStates,
          });
        }
        clearSelection();
        showToast(
          res.truncated
            ? `${label} (applied to first ${res.updatedCount.toLocaleString("en-US")})`
            : label,
          true
        );
      } catch (e) {
        showToast(`Batch failed: ${String(e)}`);
      } finally {
        setBatchBusy(false);
      }
    },
    [batchBusy, selectAllMatching, selectedIds, mode, filters, applyNotesMap, pushUndo, clearSelection, showToast]
  );

  const handleUndo = useCallback(async () => {
    if (undoStack.length === 0 || batchBusy) return;
    const last = undoStack[undoStack.length - 1];
    setBatchBusy(true);
    try {
      const res = await batchRestoreNotes(last.targetType, last.previousStates);
      applyNotesMap(res.restoredNotes, res.notesSummary);
      setUndoStack((prev) => prev.slice(0, -1));
      showToast(`Undid: ${last.label}`, false);
    } catch (e) {
      showToast(`Undo failed: ${String(e)}`);
    } finally {
      setBatchBusy(false);
    }
  }, [undoStack, batchBusy, applyNotesMap, showToast]);

  // Active row helper for 1-key labeling in both List view and Rapid Triage
  const getFocusedTarget = useCallback((): {
    id: string;
    product: string;
    sessionId: string;
    seq: number;
    note?: UserNote | null;
  } | null => {
    const idx = focusedIdx >= 0 ? focusedIdx : triageOpen ? 0 : -1;
    if (idx < 0) return null;
    if (mode === "messages" && messages[idx]) {
      const m = messages[idx];
      return { id: m.id, product: m.product, sessionId: m.sessionId, seq: m.seq, note: m.note };
    }
    if (mode === "events" && events[idx]) {
      const ev = events[idx];
      return { id: ev.eventId, product: ev.product, sessionId: ev.sessionId, seq: ev.seq, note: ev.note };
    }
    return null;
  }, [focusedIdx, triageOpen, mode, messages, events]);

  // Keyboard-first shortcuts across List View, Rapid Triage, Batch Range Select & Undo
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      const tag = (e.target as HTMLElement | null)?.tagName;
      const inInput = tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT";
      if (e.key === "Escape") {
        if (hotkeysOpen) {
          setHotkeysOpen(false);
          return;
        }
        if (brandSheetOpen) {
          setBrandSheetOpen(false);
          return;
        }
        if (inspectedEventId) {
          setInspectedEventId(null);
          return;
        }
        if (filtersOpen) {
          setFiltersOpen(false);
          return;
        }
        if (selectedIds.size > 0 || selectAllMatching) {
          clearSelection();
          return;
        }
        if (triageOpen) {
          setTriageOpen(false);
          return;
        }
        if (inInput) {
          (e.target as HTMLElement).blur();
        }
        return;
      }
      if ((e.metaKey || e.ctrlKey) && !e.altKey && !e.shiftKey) {
        const mk = e.key.toLowerCase();
        if (mk === "f") {
          e.preventDefault();
          searchInputRef.current?.focus();
          searchInputRef.current?.select();
          return;
        }
        if (mk === "n") {
          e.preventDefault();
          if (mode === "newTeamup") document.getElementById("nc-composer-input")?.focus();
          else dockInputRef.current?.focus();
          return;
        }
      }
      if (inInput || e.metaKey || e.ctrlKey || e.altKey) return;

      const k = e.key.toLowerCase();
      const onControl = tag === "BUTTON" || tag === "A" || tag === "SUMMARY";

      if (e.key === "?") {
        e.preventDefault();
        setHotkeysOpen((v) => !v);
        return;
      }
      if (e.key === "/") {
        e.preventDefault();
        searchInputRef.current?.focus();
        return;
      }
      if (k === "z") {
        if (undoStack.length > 0) {
          e.preventDefault();
          void handleUndo();
        }
        return;
      }
      if (k === "f") {
        e.preventDefault();
        handleToggleTriage();
        return;
      }
      if (e.key === "0") {
        switchMode("newTeamup");
        return;
      }
      if (e.key === "1") {
        switchMode("sessions");
        return;
      }
      if (e.key === "2") {
        switchMode("messages");
        return;
      }
      if (e.key === "3") {
        switchMode("events");
        return;
      }
      if (e.key === "4") {
        switchMode("teamups");
        return;
      }
      if (e.key === "5") {
        switchMode("vault");
        return;
      }
      if (e.key === "6" && activeSessionRef) {
        switchMode("reconstruct");
        return;
      }
      if (e.key === "7") {
        switchMode("observability");
        return;
      }
      if (e.key === "8") {
        switchMode("studio");
        return;
      }
      if (e.key === "9") {
        switchMode("live");
        return;
      }
      if (k === "t") {
        setAppearance(theme === "dark" ? "light" : "dark");
        return;
      }
      if (k === "g" && glassState.native) {
        handleCycleGlassPreset();
        return;
      }
      if (k === "l") {
        setShowLabels((v) => !v);
        return;
      }
      if (triageOpen && k === "a") {
        e.preventDefault();
        setAutoAdvance((v) => !v);
        return;
      }

      if (
        mode === "live" ||
        mode === "skydive" ||
        mode === "reconstruct" ||
        mode === "newTeamup" ||
        mode === "teamups" ||
        mode === "vault" ||
        mode === "observability" ||
        mode === "studio"
      )
        return;

      const maxLen =
        mode === "sessions" ? sessions.length : mode === "messages" ? messages.length : events.length;

      // Navigation (with Shift+J/K keyboard sweep range select!)
      if (k === "j" || e.key === "ArrowDown" || (triageOpen && e.key === "ArrowRight")) {
        e.preventDefault();
        if (e.shiftKey && !triageOpen && (mode === "messages" || mode === "events") && maxLen > 0) {
          const nextIdx = Math.min(maxLen - 1, Math.max(0, focusedIdx + 1));
          setFocusedIdx(nextIdx);
          const id = visibleSelectableIds[nextIdx];
          if (id) handleToggleSelectItem(id, nextIdx, true);
        } else if (triageOpen) {
          handleStepNext();
        } else {
          setFocusedIdx((i) => Math.min(Math.max(0, maxLen - 1), i + 1));
        }
        return;
      }

      if (k === "k" || e.key === "ArrowUp" || (triageOpen && e.key === "ArrowLeft")) {
        e.preventDefault();
        if (e.shiftKey && !triageOpen && (mode === "messages" || mode === "events") && maxLen > 0) {
          const prevIdx = Math.max(0, focusedIdx - 1);
          setFocusedIdx(prevIdx);
          const id = visibleSelectableIds[prevIdx];
          if (id) handleToggleSelectItem(id, prevIdx, true);
        } else if (triageOpen) {
          handleStepPrev();
        } else {
          setFocusedIdx((i) => Math.max(0, i - 1));
        }
        return;
      }

      // Open or inspect: Return, Space, or O
      if (e.key === "Enter" || k === "o" || (e.key === " " && !triageOpen)) {
        if (onControl && k !== "o") return;
        const idx = focusedIdx >= 0 ? focusedIdx : triageOpen ? 0 : -1;
        if (idx < 0) return;
        e.preventDefault();
        if (mode === "sessions" && sessions[idx]) {
          openSession(sessions[idx].product, sessions[idx].sessionId);
        } else if (mode === "messages" && messages[idx]) {
          setInspectedEventId(messages[idx].id);
        } else if (mode === "events" && events[idx]) {
          setInspectedEventId(events[idx].eventId);
        }
        return;
      }

      const target = getFocusedTarget();
      if (!target) return;

      if (k === "r") {
        e.preventDefault();
        openSession(target.product, target.sessionId, target.seq);
        return;
      }

      if (k === "x" || (e.key === " " && triageOpen && !onControl)) {
        e.preventDefault();
        const idx = focusedIdx >= 0 ? focusedIdx : 0;
        handleToggleSelectItem(target.id, idx, e.shiftKey);
        return;
      }

      // 1-Key Rapid Labeling (works in BOTH Rapid Triage AND focused list row!)
      const triggerAuthor = (desired: AuthorOverride) => {
        const cur: AuthorOverride = target.note?.authorOverride || "";
        const next: AuthorOverride = cur === desired ? "" : desired;
        const lbl =
          next === "darrell"
            ? "Marked as Me"
            : next === "notDarrell"
            ? "Marked as Not Me (Agent)"
            : next === "unsure"
            ? "Marked as Unsure"
            : "Reverted to pipeline author";
        void handlePatchAndAdvance(
          { targetType: "event", targetId: target.id, authorOverride: next, merge: true },
          lbl,
          triageOpen && autoAdvance && Boolean(next)
        );
      };

      if (k === "m") {
        e.preventDefault();
        triggerAuthor("darrell");
      } else if (k === "n") {
        e.preventDefault();
        triggerAuthor("notDarrell");
      } else if (k === "u") {
        e.preventDefault();
        triggerAuthor("unsure");
      } else if (k === "b") {
        e.preventDefault();
        const next = !target.note?.ruleBug;
        void handleQuickPatch(
          { targetType: "event", targetId: target.id, ruleBug: next, merge: true },
          next ? "Flagged classifier rule bug" : "Cleared rule bug flag"
        );
      } else if (k === "s") {
        e.preventDefault();
        const cur: CurationStatus = target.note?.sftStatus || "";
        const next: CurationStatus = cur === "" ? "include" : cur === "include" ? "exclude" : "";
        void handleQuickPatch(
          { targetType: "event", targetId: target.id, sftStatus: next, merge: true },
          next === "include" ? "SFT: Keep" : next === "exclude" ? "SFT: Drop" : "Cleared SFT"
        );
      } else if (k === "e") {
        e.preventDefault();
        const cur: CurationStatus = target.note?.evalStatus || "";
        const next: CurationStatus = cur === "" ? "include" : cur === "include" ? "exclude" : "";
        void handleQuickPatch(
          { targetType: "event", targetId: target.id, evalStatus: next, merge: true },
          next === "include" ? "Eval: Keep" : next === "exclude" ? "Eval: Drop" : "Cleared Eval"
        );
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [
    hotkeysOpen,
    brandSheetOpen,
    inspectedEventId,
    filtersOpen,
    selectedIds.size,
    selectAllMatching,
    clearSelection,
    triageOpen,
    undoStack.length,
    handleUndo,
    handleToggleTriage,
    mode,
    sessions,
    messages,
    events,
    focusedIdx,
    activeSessionRef,
    switchMode,
    openSession,
    visibleSelectableIds,
    handleToggleSelectItem,
    handleStepNext,
    handleStepPrev,
    getFocusedTarget,
    handlePatchAndAdvance,
    handleQuickPatch,
    autoAdvance,
    glassState.native,
    handleCycleGlassPreset,
    setAppearance,
    theme,
  ]);

  const activeFilterCount = useMemo(() => {
    let n = 0;
    if (filters.q) n++;
    n += filters.products.length + filters.snapshots.length + filters.hosts.length + filters.clients.length;
    n += filters.authors.length + filters.signals.length + filters.modalities.length + filters.vias.length + filters.rules.length;
    n += filters.roles.length + filters.kinds.length + filters.secretKinds.length + filters.piiKinds.length;
    n += filters.benchmarkSplits.length + filters.dataClasses.length;
    if (filters.model) n++;
    if (filters.tool) n++;
    if (filters.sessionId) n++;
    if (filters.dateFrom || filters.dateTo) n++;
    if (filters.isCanonical !== "all") n++;
    if (filters.onMainPath !== "all") n++;
    if (filters.hasSecret !== "all") n++;
    if (filters.authorOverride || filters.sftStatus || filters.evalStatus || filters.ruleBug) n++;
    if (filters.hasPii || filters.hasRemovedSpans || filters.hasPasted || filters.hasAttachments || filters.hasLabels || filters.hasNotes) n++;
    return n;
  }, [filters]);

  const showTriage = triageOpen && (mode === "messages" || mode === "events");

  const handleSearch = (q: string) => {
    if (!isListMode) switchMode("events");
    updateFilters({ q, offset: 0 });
  };

  const handleAddSearchToken = (token: string) => {
    if (mode !== "events") switchMode("events");
    const parts = filters.q.split(/\s+/).filter(Boolean);
    const nextQ = parts.includes(token) ? filters.q : [...parts, token].join(" ");
    updateFilters({ q: nextQ, offset: 0 });
  };

  const handleDockSubmit = (text: string, recipients: string[]) => {
    setChatSeed({ text, recipients, nonce: Date.now(), autoSend: true });
    switchMode("newTeamup");
  };

  return (
    <div
      className={`tf-app ${glassState.native ? "is-native" : ""}`}
      data-mode={mode}
      style={
        glassState.native && glassState.insets && glassState.insets.top > 0
          ? ({ "--inset-top": `${glassState.insets.top}px` } as React.CSSProperties)
          : undefined
      }
    >
      <Toolbar
        glass={glassState}
        mode={mode}
        meta={meta}
        searchQuery={filters.q}
        setSearchQuery={handleSearch}
        searchMode={filters.searchMode}
        toggleSearchMode={() =>
          updateFilters({
            searchMode: filters.searchMode === "fts" ? "contains" : "fts",
            offset: 0,
          })
        }
        searchInputRef={searchInputRef}
        appearance={appearance}
        setAppearance={setAppearance}
        filtersOpen={filtersOpen}
        onToggleFilters={() => {
          if (!isListMode) switchMode("events");
          setFiltersOpen((v) => !v);
        }}
        activeFilterCount={activeFilterCount}
        triageOpen={showTriage}
        onToggleTriage={handleToggleTriage}
        onOpenHotkeys={() => setHotkeysOpen(true)}
        onOpenBrandSheet={() => setBrandSheetOpen(true)}
        activePresetId={activePresetId}
        onApplyPreset={handleApplyPreset}
        showLabels={showLabels}
        toggleShowLabels={() => setShowLabels((v) => !v)}
        onCycleGlassPreset={handleCycleGlassPreset}
        queryMs={queryMs}
        onHome={() => switchMode("events")}
      />

      <Sidebar
        mode={mode}
        setMode={switchMode}
        meta={meta}
        liveSessionsCount={liveSessionsCount}
        skydiveActive={skydiveActive}
        teamupsCount={teamupsCount}
        activeSessionLabel={activeSessionRef ? activeSessionRef.sessionId : null}
        watchdogAlert={watchdogAlert}
        integrityHealthy={integrityHealthy}
      />

      <div className="tf-work">
        <div className="tf-stage-col">
          <main className="tf-view">
            <ErrorBoundary
              resetKey={mode}
              onOpenSkydive={mode !== "skydive" ? () => switchMode("skydive") : undefined}
            >
              {isListMode && (
                <FilterRail
                  meta={meta}
                  mode={mode}
                  filters={filters}
                  updateFilters={updateFilters}
                  onReset={handleReset}
                  open={filtersOpen}
                  onClose={() => setFiltersOpen(false)}
                />
              )}

              {mode === "live" ? (
                <LiveSessionsView
                  initialPaneId={selectedLivePaneId}
                  onInitialPaneConsumed={() => setSelectedLivePaneId(null)}
                  onOpenSession={(prod, sid) => openSession(prod, sid)}
                  onOpenTeamup={openTeamupRoot}
                  onNewChat={() => switchMode("newTeamup")}
                  onQueryMs={setQueryMs}
                  onLiveCountChange={setLiveSessionsCount}
                />
              ) : mode === "skydive" ? (
                <SkydiveMonitor
                  onQueryMs={setQueryMs}
                  onActiveChange={setSkydiveActive}
                  onHandOffToChat={(text, recipients) => {
                    setChatSeed({
                      text,
                      recipients,
                      nonce: Date.now(),
                      autoSend: false,
                      note: "Skydive handoff loaded as a draft. Check the repo, agent, model, and effort before clicking Send.",
                    });
                    switchMode("newTeamup");
                  }}
                  onOpenLive={() => switchMode("live")}
                  onShowToast={(msg) => showToast(msg)}
                />
              ) : mode === "newTeamup" ? (
                <NewTeamupView
                  seed={chatSeed}
                  onSeedConsumed={() => setChatSeed(null)}
                  onLaunched={(rootId) => openTeamupRoot(rootId)}
                  onStandardChatStarted={(paneId) => {
                    setSelectedLivePaneId(paneId);
                    switchMode("live");
                  }}
                  onOpenRuns={() => switchMode("teamups")}
                  onQueryMs={setQueryMs}
                />
              ) : mode === "teamups" ? (
                <TeamupReplayView
                  initialRootId={selectedTeamupRootId}
                  showLabels={showLabels}
                  onQueryMs={setQueryMs}
                  onCountChange={setTeamupsCount}
                />
              ) : mode === "vault" ? (
                <VaultIntegrityView
                  meta={meta}
                  showLabels={showLabels}
                  onOpenTeamup={openTeamupRoot}
                  onQueryMs={setQueryMs}
                  onHealthChange={setIntegrityHealthy}
                />
              ) : mode === "observability" ? (
                <ObservabilityView
                  showLabels={showLabels}
                  onOpenTeamup={openTeamupRoot}
                  onOpenLogsForDay={(day, provider) => {
                    switchMode("events");
                    updateFilters({
                      dateFrom: day,
                      dateTo: day,
                      products: provider === "codex" ? ["codex", "chatgpt", "codexHistory"] : [],
                      offset: 0,
                    });
                  }}
                  onQueryMs={setQueryMs}
                  onWatchdogAlertChange={setWatchdogAlert}
                  onRefreshMeta={refreshMeta}
                />
              ) : mode === "studio" ? (
                <StudioView showLabels={showLabels} onQueryMs={setQueryMs} onRefreshMeta={refreshMeta} />
              ) : mode === "reconstruct" ? (
                <SessionReconstructor
                  data={sessionData}
                  loading={sessionLoading}
                  error={sessionError}
                  highlightSeq={activeSessionRef?.focusSeq ?? null}
                  onBack={() => switchMode(prevListMode)}
                  onSwitchSession={(prod, sid, seq) => openSession(prod, sid, seq)}
                  onLoadSlice={(nextOffset) =>
                    setActiveSessionRef((prev) => (prev ? { ...prev, offset: nextOffset } : prev))
                  }
                  onInspectEvent={(eid) => setInspectedEventId(eid)}
                  onQuickPatch={handleQuickPatch}
                  selectedIds={selectedIds}
                  onToggleSelectItem={handleToggleSelectItem}
                  onSelectSessionUserTurns={handleSelectSessionUserTurns}
                  showLabels={showLabels}
                />
              ) : showTriage ? (
                <RapidTriage
                  mode={mode}
                  messages={messages}
                  events={events}
                  index={Math.max(0, focusedIdx)}
                  offset={filters.offset}
                  total={total}
                  loading={loading}
                  autoAdvance={autoAdvance}
                  onToggleAutoAdvance={() => setAutoAdvance((v) => !v)}
                  selectedIds={selectedIds}
                  onToggleSelect={handleToggleSelectById}
                  onPrev={handleStepPrev}
                  onNext={handleStepNext}
                  onPatchAndAdvance={handlePatchAndAdvance}
                  onOpenSession={openSession}
                  onInspectEvent={(eid) => setInspectedEventId(eid)}
                  onUndo={() => void handleUndo()}
                  canUndo={undoStack.length > 0}
                  onExit={() => setTriageOpen(false)}
                  showLabels={showLabels}
                />
              ) : (
                <DataTable
                  mode={mode}
                  meta={meta}
                  total={total}
                  loading={loading}
                  error={error}
                  filters={filters}
                  updateFilters={updateFilters}
                  onResetFilters={handleReset}
                  activeFilterCount={activeFilterCount}
                  sessions={sessions}
                  messages={messages}
                  events={events}
                  histogram={histograms[histogramKey] || null}
                  histogramError={histogramErrors[histogramKey] || null}
                  onRetryHistogram={handleRetryHistogram}
                  focusedIdx={focusedIdx}
                  setFocusedIdx={setFocusedIdx}
                  inspectedEventId={inspectedEventId}
                  selectedIds={selectedIds}
                  selectAllMatching={selectAllMatching}
                  onToggleSelectItem={handleToggleSelectItem}
                  onSelectPage={handleSelectPage}
                  onSelectAllMatching={() => setSelectAllMatching(true)}
                  onClearSelection={clearSelection}
                  onOpenSession={openSession}
                  onInspectEvent={(eid) => setInspectedEventId(eid)}
                  onRefreshMeta={refreshMeta}
                  metaRefreshing={metaRefreshing}
                />
              )}
            </ErrorBoundary>
          </main>

          {mode !== "newTeamup" && mode !== "live" && mode !== "skydive" && <QuickDock inputRef={dockInputRef} onSubmit={handleDockSubmit} />}
        </div>

        <SpecimenDrawer
          eventId={inspectedEventId}
          detail={eventDetail}
          loading={eventLoading}
          error={eventError}
          onClose={() => setInspectedEventId(null)}
          onOpenSession={openSession}
          onInspectEvent={(eid) => setInspectedEventId(eid)}
          onNoteSaved={handleNoteSaved}
          onQuickPatch={handleQuickPatch}
          onAddSearchToken={handleAddSearchToken}
        />
      </div>

      <BatchBar
        selectedCount={selectedIds.size}
        selectAllMatching={selectAllMatching}
        totalMatching={total}
        busy={batchBusy}
        onApply={(patch, lbl) => void handleBatchApply(patch, lbl)}
        onClearSelection={clearSelection}
      />

      <AnimatePresence>
        {toast && (
          <motion.div
            key="tf-toast"
            className="tf-toast"
            role="status"
            aria-live="polite"
            initial={{ opacity: 0, transform: "translateY(16px) scale(0.96)" }}
            animate={{ opacity: 1, transform: "translateY(0px) scale(1)" }}
            exit={{ opacity: 0, transform: "translateY(12px) scale(0.97)" }}
            transition={{ duration: 0.22, ease: [0.23, 1, 0.32, 1] }}
          >
            <CheckCircle2 size={14.5} className="tf-toast-icon" />
            <span>{toast.msg}</span>
            {toast.undoable && undoStack.length > 0 && (
              <button
                type="button"
                className="tf-toast-undo"
                onClick={() => void handleUndo()}
              >
                <Undo2 size={12} /> Undo (Z)
              </button>
            )}
          </motion.div>
        )}
      </AnimatePresence>

      <HotkeyModal open={hotkeysOpen} onClose={() => setHotkeysOpen(false)} />
      <BrandSystemModal open={brandSheetOpen} onClose={() => setBrandSheetOpen(false)} />
      <TooltipHost />
    </div>
  );
};
