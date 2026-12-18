import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  Activity,
  AlertTriangle,
  ArrowRight,
  Copy,
  Database,
  Eye,
  EyeOff,
  Flame,
  Hand,
  Layers,
  Lock,
  Mic,
  PauseCircle,
  Play,
  Radio,
  RefreshCw,
  RotateCcw,
  Search,
  Shield,
  ShieldAlert,
  ShieldCheck,
  Sliders,
  Sparkles,
  Square,
  Terminal,
  Unlock,
  Volume2,
  VolumeX,
  X,
} from "lucide-react";
import {
  controlSkydiveApp,
  fetchSkydiveExposure,
  fetchSkydiveHistory,
  fetchSkydiveRecord,
  fetchSkydiveStatus,
  fetchSkydiveTasks,
  runSkydiveBackupNow,
  setSkydiveAppApproval,
  setSkydiveMessagesPolicy,
  setSkydiveObservationBlock,
  setSkydivePreferences,
  togglePassthrough,
} from "../api";
import type {
  SkydiveExposureResponse,
  SkydiveFileItem,
  SkydiveHistogramBucket,
  SkydiveHistoryItem,
  SkydiveRecordDetail,
  SkydiveStatusResponse,
  SkydiveTaskItem,
  SkydiveTaskTone,
} from "../types";
import "../styles/skydive.css";

interface SkydiveMonitorProps {
  onQueryMs?: (ms: number | null) => void;
  onActiveChange?: (active: boolean) => void;
  onHandOffToChat?: (text: string, recipients: string[]) => void;
  onOpenLive?: () => void;
  onShowToast?: (msg: string) => void;
}

type MainTab = "feed" | "controls" | "unlinked" | "audit";
type FeedFilter = "all" | "friction" | "multi_agent" | "obs_audio" | "window_layout" | "hidden" | "paused";
type HistWindow = "all" | "24h" | "6h" | "1h";
type LaneId = "mint" | "periwinkle" | "coral" | "butter";

const HIST_LANES: ReadonlyArray<{ id: LaneId; label: string; color: string }> = [
  { id: "mint", label: "Smooth", color: "#8DFFD9" },
  { id: "periwinkle", label: "Multi-Agent", color: "#8E9EFB" },
  { id: "coral", label: "OBS / Heavy", color: "#DA7756" },
  { id: "butter", label: "Review", color: "#FFD166" },
];

function fmtTimeSec(iso: string | null | undefined): string {
  if (!iso) return "--:--:--";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso.slice(11, 19) || "--:--:--";
  return d.toLocaleTimeString([], { hour12: false, hour: "2-digit", minute: "2-digit", second: "2-digit" });
}

function fmtDayLabel(iso: string | null | undefined): string {
  if (!iso) return "Undated";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return "Undated";
  return d.toLocaleDateString([], { month: "short", day: "numeric", year: "numeric" });
}

function fmtAge(sec: number | null | undefined): string {
  if (sec == null) return "idle";
  if (sec < 60) return `${Math.round(sec)}s ago`;
  if (sec < 3600) return `${Math.round(sec / 60)}m ago`;
  return `${(sec / 3600).toFixed(1)}h ago`;
}

function fmtDur(sec: number | null | undefined): string {
  if (sec == null) return "-";
  if (sec < 60) return `${sec.toFixed(1)}s`;
  const m = Math.floor(sec / 60);
  const s = Math.round(sec % 60);
  return `${m}m ${s}s`;
}

function fmtHoursLeft(h: number | null | undefined): string {
  if (h == null) return "-";
  if (h <= 0) return "Expired";
  if (h < 24) return `${h.toFixed(1)}h left`;
  return `${(h / 24).toFixed(1)}d left`;
}

function fmtNum(n: number | null | undefined): string {
  return (n ?? 0).toLocaleString("en-US");
}

function themeLabel(t: SkydiveTaskItem): { text: string; alert?: boolean } {
  const flags = t.frictionFlags || [];
  if (t.state === "paused" || flags.includes("paused")) return { text: "PAUSED", alert: true };
  if (flags.includes("hands_off")) return { text: "HANDS-OFF", alert: true };
  if (flags.includes("freeze_or_mic")) return { text: "CHECK-IN", alert: true };
  if (t.theme === "multi_agent") return { text: "AGENTS" };
  if (t.theme === "obs_audio") return { text: "OBS/AUDIO" };
  if (flags.includes("heavy_run")) return { text: "HEAVY" };
  if (t.hidden) return { text: "HIDDEN" };
  if (t.theme === "window_layout") return { text: "LAYOUT" };
  if (t.theme === "settings_meta") return { text: "SKYDIVE" };
  return { text: t.source === "typed" ? "TYPED" : "VOICE" };
}

function taskTone(t: SkydiveTaskItem): SkydiveTaskTone {
  return t.tone || (t.state === "paused" ? "butter" : t.hidden ? "carbon" : "mint");
}

function buildHandoffPrompt(t: SkydiveTaskItem, history?: SkydiveHistoryItem[]): string {
  const title = (t.title || "").trim();
  const req = (t.request || "").trim();
  const base = req || title || `Continue Skydive task #${t.id}`;
  const followUps: string[] = [];
  if (history && history.length > 0) {
    const seen = new Set<string>([base.toLowerCase()]);
    for (const item of history) {
      if (item.kind !== "user_text" || !item.textPreview) continue;
      const txt = item.textPreview.trim();
      if (!txt || seen.has(txt.toLowerCase())) continue;
      seen.add(txt.toLowerCase());
      followUps.push(item.textTruncated ? `${txt}... (${item.textFullChars ?? txt.length} chars)` : txt);
      if (followUps.length >= 10) break;
    }
  }
  const followUpBlock =
    followUps.length > 0
      ? `\n\nFollow-up user turns from Skydive task #${t.id}:\n${followUps.map((f) => `- ${f}`).join("\n")}`
      : "";
  const notes: string[] = [];
  if (t.state === "paused") notes.push("previous Skydive attempt paused");
  if ((t.frictionFlags || []).includes("hands_off")) notes.push("user asked for guide-only / hands-off help");
  if ((t.frictionFlags || []).includes("heavy_run")) notes.push(`Skydive used ${t.linkedHistoryCount} history items`);
  const suffix = notes.length > 0 ? `\n\nContext from Skydive task #${t.id}: ${notes.join("; ")}.` : "";
  return `${base}${followUpBlock}${suffix}`;
}

export const SkydiveMonitor: React.FC<SkydiveMonitorProps> = ({
  onQueryMs,
  onActiveChange,
  onHandOffToChat,
  onOpenLive,
  onShowToast,
}) => {
  const [tab, setTab] = useState<MainTab>("feed");
  const [histWindow, setHistWindow] = useState<HistWindow>("all");
  const [selectedAccount, setSelectedAccount] = useState<string | null>(null);
  const [status, setStatus] = useState<SkydiveStatusResponse | null>(null);
  const [statusError, setStatusError] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);

  const [feedFilter, setFeedFilter] = useState<FeedFilter>("all");
  const [soloLane, setSoloLane] = useState<LaneId | null>(null);
  const [selectedBucket, setSelectedBucket] = useState<SkydiveHistogramBucket | null>(null);
  const [hoverBucket, setHoverBucket] = useState<SkydiveHistogramBucket | null>(null);
  const [searchQ, setSearchQ] = useState("");

  const [tasks, setTasks] = useState<SkydiveTaskItem[]>([]);
  const [tasksTotal, setTasksTotal] = useState(0);
  const [tasksHasMore, setTasksHasMore] = useState(false);
  const [tasksLoading, setTasksLoading] = useState(false);
  const [loadingMoreTasks, setLoadingMoreTasks] = useState(false);

  const [selectedTask, setSelectedTask] = useState<SkydiveTaskItem | null>(null);
  const [taskHistory, setTaskHistory] = useState<SkydiveHistoryItem[]>([]);
  const [taskHistoryTotal, setTaskHistoryTotal] = useState(0);
  const [taskHistoryOffset, setTaskHistoryOffset] = useState(0);
  const [taskHistoryHasMore, setTaskHistoryHasMore] = useState(false);
  const [taskHistoryTruncatedBefore, setTaskHistoryTruncatedBefore] = useState(false);
  const [taskFiles, setTaskFiles] = useState<SkydiveFileItem[]>([]);
  const [taskKind, setTaskKind] = useState("all");
  const [taskHistLoading, setTaskHistLoading] = useState(false);
  const [loadingMoreHistory, setLoadingMoreHistory] = useState(false);

  const [unlinkedItems, setUnlinkedItems] = useState<SkydiveHistoryItem[]>([]);
  const [unlinkedTotal, setUnlinkedTotal] = useState(0);
  const [unlinkedHasMore, setUnlinkedHasMore] = useState(false);
  const [unlinkedKind, setUnlinkedKind] = useState("all");
  const [unlinkedLoading, setUnlinkedLoading] = useState(false);
  const [loadingMoreUnlinked, setLoadingMoreUnlinked] = useState(false);

  const [exposure, setExposure] = useState<SkydiveExposureResponse | null>(null);
  const [exposureLoading, setExposureLoading] = useState(false);
  const [manualBundleId, setManualBundleId] = useState("");

  const [rawModal, setRawModal] = useState<SkydiveRecordDetail | null>(null);
  const [rawLoading, setRawLoading] = useState(false);

  const [busyAction, setBusyAction] = useState<string | null>(null);
  const [confirmControl, setConfirmControl] = useState<"restart" | "stop" | null>(null);
  const [actionBanner, setActionBanner] = useState<string | null>(null);
  const [copiedKey, setCopiedKey] = useState<string | null>(null);

  // Local browser voice readback toggle (solves Kokoro TTS crash loop without LaunchAgents!)
  const [speakUpdates, setSpeakUpdates] = useState(false);
  const lastSpokenTaskIdRef = useRef<number | null>(null);
  const esRef = useRef<EventSource | null>(null);

  const notify = useCallback(
    (msg: string) => {
      setActionBanner(msg);
      onShowToast?.(msg);
    },
    [onShowToast]
  );

  const speakText = useCallback((text: string) => {
    if (typeof window === "undefined" || !("speechSynthesis" in window)) return;
    try {
      window.speechSynthesis.cancel();
      const u = new SpeechSynthesisUtterance(text);
      u.rate = 1.08;
      window.speechSynthesis.speak(u);
    } catch {
      // Ignore browser speech errors
    }
  }, []);

  const loadStatus = useCallback(
    async (win: HistWindow = histWindow, acct: string | null = selectedAccount) => {
      const t0 = performance.now();
      try {
        const res = await fetchSkydiveStatus(acct, undefined, win);
        setStatus(res);
        setStatusError(null);
        onActiveChange?.(Boolean(res.live?.running || res.live?.rtcActive));
        onQueryMs?.(performance.now() - t0);
      } catch (e) {
        setStatusError(String(e));
      } finally {
        setLoading(false);
      }
    },
    [histWindow, selectedAccount, onActiveChange, onQueryMs]
  );

  const loadTasks = useCallback(async () => {
    setTasksLoading(true);
    const isUnfiltered = feedFilter === "all" && !soloLane && !selectedBucket && !searchQ.trim();
    try {
      const res = await fetchSkydiveTasks({
        account: selectedAccount,
        filter: feedFilter,
        tone: soloLane || "",
        q: searchQ,
        startTs: selectedBucket ? selectedBucket.startTs : null,
        endTs: selectedBucket ? selectedBucket.endTs : null,
        limit: 250,
        offset: 0,
      });
      const loaded = res.items || [];
      setTasks(loaded);
      setTasksTotal(res.total || 0);
      setTasksHasMore(Boolean(res.hasMore ?? loaded.length < (res.total || 0)));
      // Only update / trigger voice readback against the unfiltered feed so toggling filters never speaks old tasks.
      if (isUnfiltered && loaded.length > 0) {
        const newest = loaded[0];
        if (lastSpokenTaskIdRef.current !== null && newest.id > lastSpokenTaskIdRef.current) {
          if (speakUpdates) {
            speakText(`Skydive task ${newest.id}: ${newest.title || newest.request}`);
          }
          lastSpokenTaskIdRef.current = newest.id;
        } else if (lastSpokenTaskIdRef.current === null) {
          lastSpokenTaskIdRef.current = newest.id;
        }
      }
    } catch {
      // Keep previous list on transient error
    } finally {
      setTasksLoading(false);
    }
  }, [selectedAccount, feedFilter, soloLane, searchQ, selectedBucket, speakUpdates, speakText]);

  const loadMoreTasks = useCallback(async () => {
    if (loadingMoreTasks || !tasksHasMore) return;
    setLoadingMoreTasks(true);
    try {
      const res = await fetchSkydiveTasks({
        account: selectedAccount,
        filter: feedFilter,
        tone: soloLane || "",
        q: searchQ,
        startTs: selectedBucket ? selectedBucket.startTs : null,
        endTs: selectedBucket ? selectedBucket.endTs : null,
        limit: 250,
        offset: tasks.length,
      });
      const nextItems = res.items || [];
      setTasks((prev) => {
        const seen = new Set(prev.map((t) => t.id));
        const merged = [...prev];
        for (const item of nextItems) {
          if (!seen.has(item.id)) merged.push(item);
        }
        return merged;
      });
      setTasksTotal(res.total || 0);
      setTasksHasMore(Boolean(res.hasMore ?? tasks.length + nextItems.length < (res.total || 0)));
    } finally {
      setLoadingMoreTasks(false);
    }
  }, [loadingMoreTasks, tasksHasMore, selectedAccount, feedFilter, soloLane, searchQ, selectedBucket, tasks.length]);

  const loadExposure = useCallback(async () => {
    setExposureLoading(true);
    try {
      const res = await fetchSkydiveExposure(selectedAccount);
      setExposure(res);
    } finally {
      setExposureLoading(false);
    }
  }, [selectedAccount]);

  const loadUnlinked = useCallback(async () => {
    setUnlinkedLoading(true);
    try {
      const res = await fetchSkydiveHistory({
        account: selectedAccount,
        unlinked: true,
        kind: unlinkedKind,
        limit: 200,
        offset: 0,
      });
      const loaded = res.items || [];
      setUnlinkedItems(loaded);
      setUnlinkedTotal(res.total || 0);
      setUnlinkedHasMore(Boolean(res.hasMore ?? loaded.length < (res.total || 0)));
    } finally {
      setUnlinkedLoading(false);
    }
  }, [selectedAccount, unlinkedKind]);

  const loadMoreUnlinked = useCallback(async () => {
    if (loadingMoreUnlinked || !unlinkedHasMore) return;
    setLoadingMoreUnlinked(true);
    try {
      const res = await fetchSkydiveHistory({
        account: selectedAccount,
        unlinked: true,
        kind: unlinkedKind,
        limit: 200,
        offset: unlinkedItems.length,
      });
      const nextItems = res.items || [];
      setUnlinkedItems((prev) => {
        const seen = new Set(prev.map((it) => it.id));
        const merged = [...prev];
        for (const it of nextItems) {
          if (!seen.has(it.id)) merged.push(it);
        }
        return merged;
      });
      setUnlinkedTotal(res.total || 0);
      setUnlinkedHasMore(Boolean(res.hasMore ?? unlinkedItems.length + nextItems.length < (res.total || 0)));
    } finally {
      setLoadingMoreUnlinked(false);
    }
  }, [loadingMoreUnlinked, unlinkedHasMore, selectedAccount, unlinkedKind, unlinkedItems.length]);

  const loadTaskTimeline = useCallback(
    async (taskId: number, kind: string, opts?: { offset?: number; tail?: boolean; append?: boolean }) => {
      const isAppend = Boolean(opts?.append);
      if (isAppend) setLoadingMoreHistory(true);
      else setTaskHistLoading(true);
      try {
        const res = await fetchSkydiveHistory({
          account: selectedAccount,
          taskId,
          kind,
          limit: 300,
          offset: opts?.offset ?? 0,
          tail: opts?.tail,
        });
        const loaded = res.items || [];
        if (isAppend) {
          setTaskHistory((prev) => {
            const seen = new Set(prev.map((it) => it.id));
            const merged = [...prev];
            for (const it of loaded) {
              if (!seen.has(it.id)) merged.push(it);
            }
            return merged;
          });
        } else {
          setTaskHistory(loaded);
          setTaskHistoryOffset(res.offset ?? 0);
          setTaskHistoryTruncatedBefore(Boolean(res.truncatedBefore));
        }
        setTaskHistoryTotal(res.total || 0);
        setTaskHistoryHasMore(Boolean(res.hasMore));
        setTaskFiles(res.files || []);
      } finally {
        if (isAppend) setLoadingMoreHistory(false);
        else setTaskHistLoading(false);
      }
    },
    [selectedAccount]
  );

  useEffect(() => {
    void loadStatus(histWindow, selectedAccount);
  }, [loadStatus, histWindow, selectedAccount]);

  useEffect(() => {
    void loadTasks();
  }, [loadTasks]);

  useEffect(() => {
    if (tab === "controls" || tab === "audit") {
      void loadExposure();
    } else if (tab === "unlinked") {
      void loadUnlinked();
    }
  }, [tab, loadExposure, loadUnlinked]);

  useEffect(() => {
    if (selectedTask) {
      void loadTaskTimeline(selectedTask.id, taskKind);
    }
  }, [selectedTask, taskKind, loadTaskTimeline]);

  // Keep SSE callbacks in a ref so filtering/searching/tab switches never tear down or storm /api/skydive/stream.
  const sseCallbacksRef = useRef({
    loadStatus,
    loadTasks,
    loadExposure,
    loadUnlinked,
    histWindow,
    selectedAccount,
    tab,
  });
  sseCallbacksRef.current = {
    loadStatus,
    loadTasks,
    loadExposure,
    loadUnlinked,
    histWindow,
    selectedAccount,
    tab,
  };

  // Live SSE updates when Skydive WAL or approval files change (scoped strictly to selectedAccount).
  useEffect(() => {
    const streamUrl = selectedAccount
      ? `/api/skydive/stream?account=${encodeURIComponent(selectedAccount)}`
      : "/api/skydive/stream";
    const es = new EventSource(streamUrl);
    esRef.current = es;
    const onChanged = () => {
      const cur = sseCallbacksRef.current;
      void cur.loadStatus(cur.histWindow, cur.selectedAccount);
      void cur.loadTasks();
      if (cur.tab === "controls" || cur.tab === "audit") void cur.loadExposure();
      if (cur.tab === "unlinked") void cur.loadUnlinked();
    };
    es.addEventListener("changed", onChanged);
    return () => {
      es.removeEventListener("changed", onChanged);
      es.close();
      esRef.current = null;
    };
  }, [selectedAccount]);

  // Session & safety control handlers
  const handleControl = async (
    action: "focus" | "launch" | "restart" | "stop" | "open_accessibility" | "open_screen_recording",
    force = false
  ) => {
    setBusyAction(`ctrl:${action}`);
    try {
      const res = await controlSkydiveApp(action, force);
      if (!res.ok) {
        if (res.code === "rtc_active" && (action === "restart" || action === "stop")) {
          setConfirmControl(action);
        }
        notify(res.error || `Skydive action ${action} blocked`);
        return;
      }
      setConfirmControl(null);
      notify(res.detail || `Skydive action ${action} complete`);
      window.setTimeout(() => void loadStatus(histWindow, selectedAccount), 900);
    } catch (e) {
      notify(`Control failed: ${String(e)}`);
    } finally {
      setBusyAction(null);
    }
  };

  const handlePref = async (payload: { launcherInput?: "voice" | "text"; cursorSpeed?: "slow" | "normal" | "fast" }) => {
    setBusyAction("prefs");
    try {
      await setSkydivePreferences(payload);
      const label = payload.launcherInput
        ? `Launcher switched to ${payload.launcherInput}`
        : `Cursor speed set to ${payload.cursorSpeed}`;
      notify(label);
      await loadStatus(histWindow);
    } catch (e) {
      notify(`Preference update failed: ${String(e)}`);
    } finally {
      setBusyAction(null);
    }
  };

  const handleBackupNow = async () => {
    setBusyAction("backup");
    try {
      // skippedSources lists optional Skydive stores with no local files; permissionGaps lists macOS TCC-blocked paths.
      const res: Awaited<ReturnType<typeof runSkydiveBackupNow>> & {
        skippedSources?: string[];
        permissionGaps?: Array<{ key?: string }>;
      } = await runSkydiveBackupNow();
      const skipped = Array.isArray(res.skippedSources) ? res.skippedSources.filter(Boolean) : [];
      const gaps = Array.isArray(res.permissionGaps)
        ? res.permissionGaps.map((g) => g?.key).filter((k): k is string => Boolean(k))
        : [];
      const parts = [`Backed up Skydive snapshot ${res.snapshot || "now"}`];
      if (skipped.length > 0) {
        parts.push(
          `Skipped ${skipped.length} optional ${skipped.length === 1 ? "store" : "stores"} not found on this Mac: ${skipped.join(", ")}`
        );
      }
      if (gaps.length > 0) {
        parts.push(
          `Recorded ${gaps.length} macOS permission ${gaps.length === 1 ? "gap" : "gaps"} (grant Full Disk Access to include): ${gaps.join(", ")}`
        );
      }
      notify(parts.join(". "));
      await loadStatus(histWindow);
    } catch (e) {
      notify(`Backup failed: ${String(e)}`);
    } finally {
      setBusyAction(null);
    }
  };

  const handleToggleAppApproval = async (bundleId: string, nextApproved: boolean) => {
    setBusyAction(`app:${bundleId}`);
    try {
      await setSkydiveAppApproval(bundleId, nextApproved);
      notify(nextApproved ? `${bundleId}: Hands-On enabled` : `${bundleId}: switched to Guide Only (Hands-Off)`);
      await Promise.all([loadExposure(), loadStatus(histWindow)]);
    } catch (e) {
      notify(`Approval update failed: ${String(e)}`);
    } finally {
      setBusyAction(null);
    }
  };

  const handleToggleBlock = async (bundleId: string, nextBlocked: boolean) => {
    setBusyAction(`blk:${bundleId}`);
    try {
      await setSkydiveObservationBlock(bundleId, nextBlocked);
      notify(nextBlocked ? `${bundleId}: hidden from Skysight` : `${bundleId}: visible to Skysight again`);
      await Promise.all([loadExposure(), loadStatus(histWindow)]);
    } catch (e) {
      notify(`Blocklist update failed: ${String(e)}`);
    } finally {
      setBusyAction(null);
    }
  };

  const handleMessagesLock = async (payload: { readAllowAll?: boolean; sendAllowAll?: boolean }) => {
    setBusyAction("messages");
    try {
      const res = await setSkydiveMessagesPolicy(payload);
      notify(
        `Messages policy updated · Read: ${res.messagesReadAllowAll ? "Allow All" : "Ask Per Chat"} · Send: ${
          res.messagesSendAllowAll ? "Allow All" : "Locked"
        }`
      );
      await Promise.all([loadExposure(), loadStatus(histWindow)]);
    } catch (e) {
      notify(`Messages policy update failed: ${String(e)}`);
    } finally {
      setBusyAction(null);
    }
  };

  const handleTogglePassthrough = async (enable: boolean) => {
    setBusyAction("pt");
    try {
      await togglePassthrough(enable);
      notify(enable ? "127.0.0.1 pass-through logger started" : "Pass-through logger stopped");
      await loadStatus(histWindow);
    } catch (e) {
      notify(`Pass-through toggle failed: ${String(e)}`);
    } finally {
      setBusyAction(null);
    }
  };

  const handleHandOffTask = useCallback(
    async (task: SkydiveTaskItem, existingHistory?: SkydiveHistoryItem[]) => {
      if (!onHandOffToChat) return;
      let userHistory = existingHistory;
      if ((task.userTextCount ?? 0) > 0) {
        try {
          const res = await fetchSkydiveHistory({
            account: selectedAccount,
            taskId: task.id,
            kind: "user_text",
            limit: 20,
          });
          if (res.items && res.items.length > 0) {
            userHistory = res.items;
          }
        } catch {
          // Fall back cleanly to any already-loaded history items.
        }
      }
      onHandOffToChat(buildHandoffPrompt(task, userHistory), []);
    },
    [onHandOffToChat, selectedAccount]
  );

  const openRawRecord = async (kind: "task" | "history_item" | "file" | "skysight_event", id: string) => {
    setRawLoading(true);
    try {
      const detail = await fetchSkydiveRecord(kind, id, selectedAccount);
      setRawModal(detail);
    } catch (e) {
      notify(`Could not inspect record: ${String(e)}`);
    } finally {
      setRawLoading(false);
    }
  };

  const copyText = async (key: string, value: string) => {
    try {
      if (!navigator.clipboard?.writeText) {
        throw new Error("Clipboard API unavailable");
      }
      await navigator.clipboard.writeText(value);
      setCopiedKey(key);
      window.setTimeout(() => setCopiedKey((cur) => (cur === key ? null : cur)), 1600);
    } catch {
      notify("Could not copy to clipboard. Copy the text manually.");
    }
  };

  const maxItemsInList = useMemo(
    () => Math.max(10, ...tasks.map((t) => t.linkedHistoryCount || 0)),
    [tasks]
  );

  // Merge approved + Skysight-observed apps into one unified Hands-Off Control Board
  const unifiedApps = useMemo(() => {
    if (!exposure) return [];
    const map = new Map<
      string,
      {
        bundleId: string;
        name: string;
        approved: boolean;
        blocked: boolean;
        events: number;
      }
    >();
    for (const a of exposure.permissions.approvedApps) {
      map.set(a.bundleId, {
        bundleId: a.bundleId,
        name: a.displayName || a.bundleId,
        approved: true,
        blocked: Boolean(a.blockedInSkysight),
        events: a.observedEvents || 0,
      });
    }
    for (const o of exposure.skysight.observedApps) {
      if (!o.bundleId) continue;
      const prev = map.get(o.bundleId);
      if (prev) {
        prev.name = o.name || prev.name;
        prev.events = Math.max(prev.events, o.events);
        prev.blocked = prev.blocked || Boolean(o.blockedInSkysight);
      } else {
        map.set(o.bundleId, {
          bundleId: o.bundleId,
          name: o.name || o.bundleId,
          approved: o.approvedForControl,
          blocked: Boolean(o.blockedInSkysight),
          events: o.events,
        });
      }
    }
    return Array.from(map.values()).sort((a, b) => {
      if (a.approved !== b.approved) return a.approved ? -1 : 1;
      return b.events - a.events;
    });
  }, [exposure]);

  // Group tasks by local calendar date for crisp day separators (matching Screenshot 2!)
  const groupedTasks = useMemo(() => {
    const out: Array<{ day: string; rows: SkydiveTaskItem[] }> = [];
    for (const t of tasks) {
      const day = fmtDayLabel(t.createdUtc);
      const last = out[out.length - 1];
      if (!last || last.day !== day) {
        out.push({ day, rows: [t] });
      } else {
        last.rows.push(t);
      }
    }
    return out;
  }, [tasks]);

  const isInstalled = Boolean(status?.installed);
  const accounts = status?.accounts || [];
  const activeAccountId = selectedAccount || status?.activeAccount || "";
  const secondaryExpiring = status?.allAccountsExpiry?.secondaryExpiringWithin24h || [];
  const live = status?.live;
  const summary = status?.summary;
  const histogram = status?.histogram;
  const prefs = status?.preferences || {};
  const perms = status?.permissionsSummary;
  const backup = status?.backup;
  const transport = status?.transport;
  const audit = status?.coverageAudit;

  const handleSelectAccount = (nextAccount: string) => {
    setSelectedAccount(nextAccount || null);
    setSelectedTask(null);
    setSelectedBucket(null);
    setConfirmControl(null);
    lastSpokenTaskIdRef.current = null;
  };

  const isStale = Boolean(live?.running && (live?.ageSeconds ?? 0) > 180);
  const statusPillClass = !live?.running
    ? "is-danger"
    : isStale
    ? "is-warn"
    : live?.rtcActive
    ? ""
    : "is-idle";
  const statusPillText = !live?.running
    ? "Stopped"
    : live?.rtcActive
    ? `Live RTC · ${fmtAge(live.ageSeconds)}`
    : isStale
    ? `Quiet ${fmtAge(live.ageSeconds)}`
    : `Running · ${fmtAge(live.ageSeconds)}`;

  const activeBucketReadout = hoverBucket || selectedBucket;

  return (
    <div className="sky-root">
      {/* ============================================================
          PURE #000000 TOP COMMAND + MULTI-LANE HISTOGRAM STAGE
          ============================================================ */}
      <section className="sky-stage" aria-label="Skydive session control and activity timeline">
        <div className="sky-hero">
          <div className="sky-hero-top">
            <button
              type="button"
              className={`sky-mascot-disc ${live?.rtcActive ? "is-rtc" : !live?.running || isStale ? "is-stale" : ""}`}
              disabled={!isInstalled || busyAction !== null}
              onClick={() => void handleControl("focus")}
              title={isInstalled ? "Click to bring Skydive to front" : "Skydive is not installed on this Mac"}
              aria-label="Bring Skydive to front"
            >
              <img src="/brand/mascots/skydive.png" alt="Skydive mascot" width={66} height={66} draggable={false} />
            </button>
            <div className="sky-hero-meta">
              <div className="sky-title-row">
                <h2 className="sky-title">Skydive</h2>
                <span className={`sky-status-pill ${statusPillClass}`}>
                  <span className="sky-pulse-dot" />
                  {statusPillText}
                </span>
                {accounts.length > 1 && (
                  <select
                    className="sky-account-select mono"
                    aria-label="Skydive account"
                    value={activeAccountId}
                    onChange={(e) => handleSelectAccount(e.target.value)}
                    title="Switch local Skydive account database"
                  >
                    {accounts.map((acc) => (
                      <option key={acc.accountId} value={acc.accountId}>
                        Acct {acc.shortId}
                      </option>
                    ))}
                  </select>
                )}
                {secondaryExpiring.length > 0 && (
                  <button
                    type="button"
                    className="sky-status-pill is-danger"
                    style={{ border: 0, cursor: "pointer" }}
                    onClick={() => handleSelectAccount(secondaryExpiring[0].accountId)}
                    title={`Account ${secondaryExpiring[0].shortId} has records expiring within 24 hours (${fmtHoursLeft(
                      secondaryExpiring[0].earliestHoursRemaining
                    )}). Click to switch and back up.`}
                  >
                    Other acct &lt;24h
                  </button>
                )}
                {summary && (summary.tasksPaused ?? 0) > 0 && (
                  <button
                    type="button"
                    className="sky-status-pill is-warn"
                    style={{ border: 0, cursor: "pointer" }}
                    onClick={() => {
                      setTab("feed");
                      setFeedFilter("paused");
                    }}
                    title="Jump to paused Skydive tasks"
                  >
                    {summary.tasksPaused} paused
                  </button>
                )}
              </div>
              <div className="sky-subline mono">
                <span>
                  <strong>{fmtNum(summary?.tasksTotal)}</strong> tasks ({fmtNum(summary?.tasksHidden)} hidden)
                </span>
                <span>·</span>
                <span>
                  <strong>{fmtNum(summary?.historyTotal)}</strong> records
                </span>
                <span>·</span>
                <span>
                  Expiry <strong>{fmtHoursLeft(summary?.earliestHoursRemaining)}</strong>
                </span>
                {backup?.latestSnapshot && (
                  <>
                    <span>·</span>
                    <span>Backed up ✓</span>
                  </>
                )}
              </div>
            </div>
          </div>

          {/* Direct Session Controls (Cursor Speed, Restart, Stop, Speak, Backup) */}
          <div className="sky-controls">
            <button
              type="button"
              className="sky-stage-btn is-mint"
              disabled={!isInstalled || busyAction !== null}
              onClick={() => void handleControl("focus")}
              title={isInstalled ? "Bring Skydive window to front" : "Skydive is not installed on this Mac"}
            >
              <Play size={12} /> Focus
            </button>
            <button
              type="button"
              className="sky-stage-btn is-butter"
              disabled={!isInstalled || busyAction !== null}
              onClick={() => setConfirmControl((prev) => (prev === "restart" ? null : "restart"))}
              title={
                isInstalled
                  ? "Quit and relaunch Skydive (asks for confirmation)"
                  : "Skydive is not installed on this Mac"
              }
            >
              <RotateCcw size={12} /> Restart
            </button>
            <button
              type="button"
              className="sky-stage-btn is-crimson"
              disabled={!isInstalled || busyAction !== null}
              onClick={() => setConfirmControl((prev) => (prev === "stop" ? null : "stop"))}
              title={isInstalled ? "Gracefully quit Skydive (asks for confirmation)" : "Skydive is not installed on this Mac"}
            >
              <Square size={11} /> Stop
            </button>

            {prefs.launcherInput && (
              <span
                className="sky-stage-btn"
                style={{ cursor: "default", opacity: 0.9 }}
                title="Read live from com.openai.sky.dive defaults. Insights keeps this value read-only."
              >
                <Mic size={11} /> {prefs.launcherInput}
              </span>
            )}

            <div className="sky-seg" role="group" aria-label="Skydive cursor speed">
              {(["slow", "normal", "fast"] as const).map((spd) => (
                <button
                  key={spd}
                  type="button"
                  className={`sky-seg-btn ${(prefs.cursorSpeed || "normal") === spd ? "is-active" : ""}`}
                  disabled={!isInstalled || busyAction !== null}
                  onClick={() => void handlePref({ cursorSpeed: spd })}
                  title={
                    isInstalled
                      ? `Write skydive.cursorSpeed=${spd} (click Restart if Skydive caches defaults)`
                      : "Skydive is not installed on this Mac"
                  }
                >
                  {spd[0].toUpperCase() + spd.slice(1)}
                </button>
              ))}
            </div>

            <button
              type="button"
              className={`sky-stage-btn ${speakUpdates ? "is-coral" : ""}`}
              disabled={!isInstalled}
              onClick={() => {
                const next = !speakUpdates;
                setSpeakUpdates(next);
                if (next) speakText("Skydive voice updates enabled in TenFour Insights.");
                else window.speechSynthesis?.cancel();
              }}
              title="Read new Skydive task summaries aloud in your browser without LaunchAgents"
            >
              {speakUpdates ? <Volume2 size={12} /> : <VolumeX size={12} />}
              {speakUpdates ? "Speaking" : "Speak"}
            </button>

            <button
              type="button"
              className="sky-stage-btn"
              disabled={!isInstalled || busyAction !== null}
              onClick={() => void handleBackupNow()}
              title={
                isInstalled
                  ? "Snapshot available Skydive and Skysight stores to your immutable local archive right now"
                  : "Skydive is not installed on this Mac"
              }
            >
              <Database size={12} /> {busyAction === "backup" ? "Backing up..." : "Backup"}
            </button>
          </div>
        </div>

        {/* Multi-Lane Black Histogram Stage (Matches Logs Screenshot 2!) */}
        <div className="sky-hist-wrap">
          <div className="sky-hist-grid">
            {HIST_LANES.map((lane) => {
              const buckets = histogram?.buckets || [];
              const maxLane = Math.max(1, histogram?.maxLaneCount || 1);
              const total = histogram?.laneTotals?.[lane.id] ?? 0;
              const isMuted = soloLane !== null && soloLane !== lane.id;
              return (
                <React.Fragment key={lane.id}>
                  <button
                    type="button"
                    className={`sky-lane-btn ${isMuted ? "is-muted" : ""} ${soloLane === lane.id ? "is-solo" : ""}`}
                    onClick={() => {
                      setTab("feed");
                      setSoloLane((prev) => (prev === lane.id ? null : lane.id));
                    }}
                    title={`Filter feed to ${lane.label} tasks`}
                  >
                    <span className="sky-lane-left">
                      <span className="sky-lane-swatch" style={{ background: lane.color }} />
                      <span>{lane.label}</span>
                    </span>
                    <span className="sky-lane-count mono">{total}</span>
                  </button>
                  <div className="sky-lane-track" role="group" aria-label={`${lane.label} timeline`}>
                    {buckets.map((b) => {
                      const val = b[lane.id] || 0;
                      const hPx = val > 0 ? Math.max(3, Math.round(22 * Math.sqrt(val / maxLane))) : 0;
                      const isSel = selectedBucket?.index === b.index;
                      return (
                        <button
                          key={b.index}
                          type="button"
                          className={`sky-bar-col ${isSel ? "is-selected" : ""}`}
                          onMouseEnter={() => setHoverBucket(b)}
                          onMouseLeave={() => setHoverBucket(null)}
                          onClick={() => {
                            setTab("feed");
                            setSelectedBucket((prev) => (prev?.index === b.index ? null : b));
                          }}
                          title={`${b.label} · ${b.totalTasks} tasks · ${b.commands} cmds`}
                          aria-label={`${b.label} ${lane.label} ${val}`}
                        >
                          {hPx > 0 && (
                            <span
                              className="sky-bar-fill"
                              style={{
                                height: `${hPx}px`,
                                background: lane.color,
                                opacity: isMuted ? 0.2 : 1,
                              }}
                            />
                          )}
                        </button>
                      );
                    })}
                  </div>
                </React.Fragment>
              );
            })}
          </div>

          <div className="sky-hist-axis mono">
            <div className="sky-hist-ticks">
              {(histogram?.timeTicks || []).map((tk) => (
                <span key={tk.index}>{tk.label}</span>
              ))}
            </div>
            <div className="sky-hist-right">
              {activeBucketReadout && (
                <span className="sky-hist-readout">
                  {activeBucketReadout.label} · {activeBucketReadout.totalTasks} tasks · {activeBucketReadout.commands} cmds
                </span>
              )}
              {selectedBucket && (
                <button
                  type="button"
                  className="sky-win-btn is-active"
                  onClick={() => setSelectedBucket(null)}
                >
                  Clear slice ×
                </button>
              )}
              {(["1h", "6h", "24h", "all"] as const).map((w) => (
                <button
                  key={w}
                  type="button"
                  className={`sky-win-btn ${histWindow === w ? "is-active" : ""}`}
                  onClick={() => {
                    setSelectedBucket(null);
                    setHistWindow(w);
                  }}
                >
                  {w === "all" ? "All" : w}
                </button>
              ))}
            </div>
          </div>
        </div>
      </section>

      {confirmControl && (
        <div
          className={`sky-confirm-bar ${live?.rtcActive ? "is-rtc-warn" : ""}`}
          role="alertdialog"
          aria-label={`Confirm Skydive ${confirmControl}`}
        >
          <div className="sky-confirm-msg">
            <AlertTriangle size={14} />
            <span>
              {live?.rtcActive
                ? `Live voice/RTC session is active. Confirming ${confirmControl} will drop the live call.`
                : `Confirm ${confirmControl} Skydive? Active desktop actions may be interrupted.`}
            </span>
          </div>
          <div className="sky-confirm-actions">
            <button
              type="button"
              className={`sky-stage-btn ${confirmControl === "stop" || live?.rtcActive ? "is-crimson" : "is-butter"}`}
              disabled={busyAction !== null}
              onClick={() => void handleControl(confirmControl, true)}
            >
              {confirmControl === "restart" ? "Confirm Restart" : "Confirm Stop"}
            </button>
            <button
              type="button"
              className="sky-stage-btn"
              disabled={busyAction !== null}
              onClick={() => setConfirmControl(null)}
            >
              Cancel
            </button>
          </div>
        </div>
      )}

      {/* ============================================================
          PRIMARY MODE TABS + LIVE AGENTS BRIDGE
          ============================================================ */}
      <div className="sky-nav-strip">
        <div className="sky-tabs" role="tablist" aria-label="Skydive sections">
          <button
            type="button"
            role="tab"
            aria-selected={tab === "feed"}
            className={`sky-tab ${tab === "feed" ? "is-active" : ""}`}
            onClick={() => setTab("feed")}
          >
            <Activity size={13} />
            Live Feed
            <span className="sky-tab-badge is-mint mono">{fmtNum(summary?.tasksTotal)}</span>
          </button>

          <button
            type="button"
            role="tab"
            aria-selected={tab === "controls"}
            className={`sky-tab ${tab === "controls" ? "is-active" : ""}`}
            onClick={() => setTab("controls")}
          >
            <Hand size={13} />
            Hands-Off &amp; Locks
            <span className="sky-tab-badge is-coral mono">{perms?.approvedAppsCount ?? 0} on</span>
          </button>

          <button
            type="button"
            role="tab"
            aria-selected={tab === "unlinked"}
            className={`sky-tab ${tab === "unlinked" ? "is-active" : ""}`}
            onClick={() => setTab("unlinked")}
          >
            <Layers size={13} />
            Unlinked
            <span className="sky-tab-badge mono">{fmtNum(summary?.historyUnlinked)}</span>
          </button>

          <button
            type="button"
            role="tab"
            aria-selected={tab === "audit"}
            className={`sky-tab ${tab === "audit" ? "is-active" : ""}`}
            onClick={() => setTab("audit")}
          >
            <ShieldCheck size={13} />
            Pass-Through &amp; Audit
          </button>
        </div>

        <div className="sky-nav-right">
          {onOpenLive && (
            <button
              type="button"
              className="sky-bridge-btn"
              onClick={onOpenLive}
              title="Jump straight to Live Claude/Codex/Gemini panes without pixel-clicking Spaces"
            >
              <Radio size={13} /> Open Live Panels
            </button>
          )}
          <button
            type="button"
            className="sky-tab"
            onClick={() => {
              void loadStatus(histWindow);
              void loadTasks();
              if (tab === "controls" || tab === "audit") void loadExposure();
              if (tab === "unlinked") void loadUnlinked();
            }}
            title="Refresh Skydive data"
          >
            <RefreshCw size={13} />
          </button>
        </div>
      </div>

      {actionBanner && (
        <div className="sky-banner" role="status">
          <span>{actionBanner}</span>
          <button
            type="button"
            className="sky-drawer-close"
            onClick={() => setActionBanner(null)}
            aria-label="Dismiss notice"
          >
            <X size={13} />
          </button>
        </div>
      )}

      {statusError && (
        <div className="sky-banner" role="alert">
          <span>Could not read Skydive state: {statusError}</span>
        </div>
      )}

      {/* ============================================================
          TAB 1: FULL-BLEED COLOR-BLOCK LIVE FEED + TASK DRAWER
          ============================================================ */}
      {tab === "feed" && (
        <>
          <div className="sky-filter-bar">
            <button
              type="button"
              className={`sky-pill ${feedFilter === "all" && !soloLane ? "is-active" : ""}`}
              onClick={() => {
                setFeedFilter("all");
                setSoloLane(null);
                setSelectedBucket(null);
              }}
            >
              All ({fmtNum(summary?.tasksTotal)})
            </button>
            <button
              type="button"
              className={`sky-pill ${feedFilter === "friction" ? "is-active-butter" : ""}`}
              onClick={() => setFeedFilter((f) => (f === "friction" ? "all" : "friction"))}
            >
              <span className="sky-pill-dot" style={{ background: "#FFD166" }} />
              Needs Review ({fmtNum(summary?.tasksWithFriction)})
            </button>
            <button
              type="button"
              className={`sky-pill ${feedFilter === "multi_agent" ? "is-active-periwinkle" : ""}`}
              onClick={() => setFeedFilter((f) => (f === "multi_agent" ? "all" : "multi_agent"))}
            >
              <span className="sky-pill-dot" style={{ background: "#8E9EFB" }} />
              Multi-Agent ({fmtNum(summary?.tasksByTheme?.multi_agent)})
            </button>
            <button
              type="button"
              className={`sky-pill ${feedFilter === "obs_audio" ? "is-active-coral" : ""}`}
              onClick={() => setFeedFilter((f) => (f === "obs_audio" ? "all" : "obs_audio"))}
            >
              <span className="sky-pill-dot" style={{ background: "#DA7756" }} />
              OBS &amp; Audio ({fmtNum(summary?.tasksByTheme?.obs_audio)})
            </button>
            <button
              type="button"
              className={`sky-pill ${feedFilter === "hidden" ? "is-active" : ""}`}
              onClick={() => setFeedFilter((f) => (f === "hidden" ? "all" : "hidden"))}
            >
              Hidden ({fmtNum(summary?.tasksHidden)})
            </button>
            <button
              type="button"
              className={`sky-pill ${feedFilter === "paused" ? "is-active-butter" : ""}`}
              onClick={() => setFeedFilter((f) => (f === "paused" ? "all" : "paused"))}
            >
              <span className="sky-pill-dot" style={{ background: "#CF1041" }} />
              Paused ({fmtNum(summary?.tasksPaused)})
            </button>

            <label className="sky-search-box" aria-label="Filter Skydive tasks">
              <Search size={13} />
              <input
                type="text"
                value={searchQ}
                onChange={(e) => setSearchQ(e.target.value)}
                placeholder={`Filter ${fmtNum(tasksTotal)} tasks...`}
                spellCheck={false}
              />
              {searchQ && (
                <button
                  type="button"
                  style={{ border: 0, background: "transparent", color: "inherit", cursor: "pointer", padding: 0 }}
                  onClick={() => setSearchQ("")}
                  aria-label="Clear search"
                >
                  <X size={12} />
                </button>
              )}
            </label>
          </div>

          <div className="sky-body">
            <div className="sky-feed-col" role="list" aria-label="Skydive task feed">
              {loading && tasks.length === 0 ? (
                <div className="sky-empty">Reading local Skydive database...</div>
              ) : status && !status.installed ? (
                <div className="sky-empty">
                  No local Skydive database found yet under ~/Library/Application Support/com.openai.sky.dive.
                </div>
              ) : tasks.length === 0 ? (
                <div className="sky-empty">
                  No Skydive tasks match this filter.{" "}
                  <button
                    type="button"
                    className="sky-inspect-link"
                    onClick={() => {
                      setFeedFilter("all");
                      setSoloLane(null);
                      setSelectedBucket(null);
                      setSearchQ("");
                    }}
                  >
                    Reset filters
                  </button>
                </div>
              ) : (
                groupedTasks.map((grp) => (
                  <React.Fragment key={grp.day}>
                    <div className="sky-day-sep mono">
                      {grp.day} · {grp.rows.length} tasks
                    </div>
                    {grp.rows.map((t) => {
                      const tone = taskTone(t);
                      const badge = themeLabel(t);
                      const isSel = selectedTask?.id === t.id;
                      const pct = Math.max(4, Math.min(100, Math.round(((t.linkedHistoryCount || 0) / maxItemsInList) * 100)));
                      return (
                        <div
                          key={t.id}
                          role="listitem"
                          tabIndex={0}
                          className={`sky-row tone-${tone} ${isSel ? "is-selected" : ""}`}
                          onClick={() => {
                            setSelectedTask(t);
                            setTaskKind("all");
                          }}
                          onKeyDown={(e) => {
                            if (e.key === "Enter" || e.key === " ") {
                              e.preventDefault();
                              setSelectedTask(t);
                              setTaskKind("all");
                            }
                          }}
                        >
                          <span className="sky-row-icon" aria-hidden="true">
                            {t.state === "paused" ? (
                              <PauseCircle size={14} strokeWidth={2.2} />
                            ) : (t.frictionFlags || []).includes("hands_off") ? (
                              <Hand size={14} strokeWidth={2.2} />
                            ) : (t.frictionFlags || []).includes("freeze_or_mic") ? (
                              <AlertTriangle size={14} strokeWidth={2.2} />
                            ) : t.theme === "multi_agent" ? (
                              <Terminal size={14} strokeWidth={2.2} />
                            ) : t.theme === "obs_audio" ? (
                              <Flame size={14} strokeWidth={2.2} />
                            ) : (
                              <Sparkles size={14} strokeWidth={2} />
                            )}
                          </span>

                          <span className="sky-row-tag mono">
                            <span>#{t.id}</span>
                            <span className={`sky-row-chip ${badge.alert ? "is-alert" : ""}`}>{badge.text}</span>
                          </span>

                          <span className="sky-row-title" title={t.request || t.title}>
                            {t.title || t.request || `(Untitled task #${t.id})`}
                          </span>

                          <span className="sky-row-actions">
                            {onHandOffToChat && (
                              <button
                                type="button"
                                className="sky-handoff-mini"
                                onClick={(e) => {
                                  e.stopPropagation();
                                  void handleHandOffTask(t);
                                }}
                                title="Load this Skydive task as an editable draft in New Chat (does not auto-send)"
                              >
                                Chat <ArrowRight size={10} />
                              </button>
                            )}
                          </span>

                          <span className="sky-meter" title={`${t.linkedHistoryCount} items · ${t.commandCount} cmds`}>
                            <span className="sky-meter-track">
                              <span className="sky-meter-fill" style={{ width: `${pct}%` }} />
                            </span>
                            <span className="sky-meter-lbl mono">
                              {t.commandCount > 0 ? `${t.commandCount} cmd` : `${t.linkedHistoryCount} it`}
                            </span>
                          </span>

                          <span className="sky-row-time mono" title={t.createdUtc || ""}>
                            {fmtTimeSec(t.createdUtc)}
                          </span>
                        </div>
                      );
                    })}
                  </React.Fragment>
                ))
              )}
              {tasksLoading && tasks.length > 0 && <div className="sky-empty">Refreshing feed...</div>}
              {tasks.length > 0 && (tasksHasMore || tasksTotal > tasks.length) && (
                <div className="sky-pager-bar">
                  <span className="mono">
                    Showing {fmtNum(tasks.length)} of {fmtNum(tasksTotal)} tasks
                  </span>
                  <button
                    type="button"
                    className="sky-page-btn"
                    disabled={loadingMoreTasks}
                    onClick={() => void loadMoreTasks()}
                  >
                    {loadingMoreTasks ? "Loading..." : `Load more (${fmtNum(tasksTotal - tasks.length)} remaining)`}
                  </button>
                </div>
              )}
            </div>

            {/* Slide-In Task Detail & Timeline Drawer */}
            {selectedTask && (
              <aside className="sky-drawer" aria-label={`Task #${selectedTask.id} detail`}>
                <div className={`sky-drawer-head tone-${taskTone(selectedTask)}`}>
                  <div className="sky-drawer-head-top">
                    <div style={{ minWidth: 0 }}>
                      <div className="mono" style={{ fontSize: 11, fontWeight: 700, opacity: 0.78 }}>
                        TASK #{selectedTask.id} · {selectedTask.state.toUpperCase()} · {fmtTimeSec(selectedTask.createdUtc)}
                        {selectedTask.hidden ? " · HIDDEN IN SKYDIVE" : ""}
                      </div>
                      <h3 className="sky-drawer-title">
                        {selectedTask.title || selectedTask.request || `Task #${selectedTask.id}`}
                      </h3>
                    </div>
                    <button
                      type="button"
                      className="sky-drawer-close"
                      onClick={() => setSelectedTask(null)}
                      aria-label="Close detail"
                    >
                      <X size={15} />
                    </button>
                  </div>

                  <div className="sky-drawer-actions">
                    {onHandOffToChat && (
                      <button
                        type="button"
                        className="sky-drawer-btn"
                        onClick={() => void handleHandOffTask(selectedTask, taskHistory)}
                        title="Load this task and its plaintext follow-up turns as an editable draft in New Chat"
                      >
                        Hand Off to New Chat <ArrowRight size={12} />
                      </button>
                    )}
                    <button
                      type="button"
                      className="sky-drawer-btn is-ghost"
                      onClick={() => void copyText("handoff", buildHandoffPrompt(selectedTask))}
                    >
                      <Copy size={12} /> {copiedKey === "handoff" ? "Copied Prompt" : "Copy Prompt"}
                    </button>
                    <button
                      type="button"
                      className="sky-drawer-btn is-ghost"
                      onClick={() =>
                        speakText(
                          `Task ${selectedTask.id}. ${selectedTask.title || selectedTask.request}. Status ${
                            selectedTask.state
                          }. ${selectedTask.commandCount} commands.`
                        )
                      }
                    >
                      <Volume2 size={12} /> Read Aloud
                    </button>
                    <button
                      type="button"
                      className="sky-drawer-btn is-ghost"
                      onClick={() => void openRawRecord("task", String(selectedTask.id))}
                    >
                      Raw JSON
                    </button>
                  </div>
                </div>

                <div className="sky-drawer-scroll">
                  {selectedTask.request && (
                    <div className="sky-request-box">
                      <div className="sky-meta-k" style={{ marginBottom: 4 }}>
                        What you asked Skydive
                      </div>
                      {selectedTask.request}
                      {selectedTask.reason && (
                        <div style={{ marginTop: 8, fontSize: 11.5, opacity: 0.75 }}>
                          <strong>Reason:</strong> {selectedTask.reason}
                        </div>
                      )}
                    </div>
                  )}

                  <div className="sky-meta-grid">
                    <div className="sky-meta-cell">
                      <div className="sky-meta-k">Duration</div>
                      <div className="sky-meta-v mono">{fmtDur(selectedTask.durationSec)}</div>
                    </div>
                    <div className="sky-meta-cell">
                      <div className="sky-meta-k">Commands</div>
                      <div className="sky-meta-v mono">{fmtNum(selectedTask.commandCount)}</div>
                    </div>
                    <div className="sky-meta-cell">
                      <div className="sky-meta-k">Records</div>
                      <div className="sky-meta-v mono">{fmtNum(selectedTask.linkedHistoryCount)}</div>
                    </div>
                  </div>

                  <div className="sky-section-head">
                    <h3>
                      Timeline (
                      {taskHistoryTotal > taskHistory.length
                        ? `${fmtNum(taskHistory.length)} of ${fmtNum(taskHistoryTotal)}`
                        : fmtNum(taskHistory.length)}
                      )
                    </h3>
                    <div style={{ display: "flex", gap: 4, flexWrap: "wrap" }}>
                      {["all", "user_text", "reasoning", "command", "command_result"].map((k) => (
                        <button
                          key={k}
                          type="button"
                          className={`sky-pill ${taskKind === k ? "is-active" : ""}`}
                          style={{ height: 22, padding: "0 8px", fontSize: 10.5 }}
                          onClick={() => setTaskKind(k)}
                        >
                          {k === "all" ? "All" : k}
                        </button>
                      ))}
                    </div>
                  </div>

                  {selectedTask && (taskHistoryHasMore || taskHistoryTruncatedBefore) && (
                    <div className="sky-pager-bar is-compact">
                      <span className="mono">
                        {taskHistoryTruncatedBefore
                          ? `Showing latest ${fmtNum(taskHistory.length)} of ${fmtNum(taskHistoryTotal)}`
                          : `Showing ${fmtNum(taskHistory.length)} of ${fmtNum(taskHistoryTotal)}`}
                      </span>
                      <div style={{ display: "flex", gap: 6, flexWrap: "wrap" }}>
                        {taskHistoryTruncatedBefore && (
                          <button
                            type="button"
                            className="sky-inspect-link"
                            disabled={taskHistLoading}
                            onClick={() => void loadTaskTimeline(selectedTask.id, taskKind, { offset: 0 })}
                          >
                            Back to start
                          </button>
                        )}
                        {taskHistoryHasMore && (
                          <>
                            <button
                              type="button"
                              className="sky-inspect-link"
                              disabled={loadingMoreHistory}
                              onClick={() =>
                                void loadTaskTimeline(selectedTask.id, taskKind, {
                                  offset: taskHistoryOffset + taskHistory.length,
                                  append: true,
                                })
                              }
                            >
                              {loadingMoreHistory ? "Loading..." : "Load more"}
                            </button>
                            <button
                              type="button"
                              className="sky-inspect-link"
                              disabled={taskHistLoading}
                              onClick={() => void loadTaskTimeline(selectedTask.id, taskKind, { tail: true })}
                            >
                              Jump to latest
                            </button>
                          </>
                        )}
                      </div>
                    </div>
                  )}

                  {taskFiles.length > 0 && (
                    <div style={{ display: "flex", gap: 6, flexWrap: "wrap" }}>
                      {taskFiles.map((f) => (
                        <button
                          key={f.id}
                          type="button"
                          className="sky-inspect-link mono"
                          onClick={() => void openRawRecord("file", f.id)}
                        >
                          File {f.id.slice(0, 12)} ({fmtNum(f.wireBytes)} B)
                        </button>
                      ))}
                    </div>
                  )}

                  <div className="sky-timeline">
                    {taskHistLoading ? (
                      <div className="sky-empty">Loading linked records...</div>
                    ) : taskHistory.length === 0 ? (
                      <div className="sky-empty">No linked history items in this filter.</div>
                    ) : (
                      taskHistory.map((item) => (
                        <div key={item.id} className="sky-tl-item">
                          <div className="sky-tl-head">
                            <span style={{ display: "inline-flex", alignItems: "center", gap: 6 }}>
                              <span className={`sky-kind-tag k-${item.kind}`}>{item.kind}</span>
                              <span className="mono" style={{ fontSize: 11, color: "var(--ink2)" }}>
                                {fmtTimeSec(item.createdUtc)}
                              </span>
                            </span>
                            <span style={{ display: "inline-flex", alignItems: "center", gap: 6 }}>
                              <span className="mono" style={{ fontSize: 10.5, color: "var(--ink2)" }}>
                                {fmtHoursLeft(item.hoursRemaining)}
                              </span>
                              <button
                                type="button"
                                className="sky-inspect-link"
                                onClick={() => void openRawRecord("history_item", item.id)}
                              >
                                {item.sealed ? "Verbatim Ciphertext" : "Raw JSON"}
                              </button>
                            </span>
                          </div>
                          {item.textPreview ? (
                            <div style={{ fontSize: 12.5, lineHeight: 1.45, whiteSpace: "pre-wrap" }}>
                              {item.textPreview}
                              {item.textTruncated && (
                                <span className="sky-trunc-note mono">
                                  {" "}
                                  ... ({fmtNum(item.textFullChars)} chars total){" "}
                                  <button
                                    type="button"
                                    className="sky-inspect-link"
                                    onClick={() => void openRawRecord("history_item", item.id)}
                                  >
                                    View full text
                                  </button>
                                </span>
                              )}
                            </div>
                          ) : (
                            <div className="mono" style={{ fontSize: 11, color: "var(--ink2)" }}>
                              Sealed payload · {fmtNum(item.ciphertextBytes)} B · sha256{" "}
                              {item.ciphertextSha256?.slice(0, 12)}
                            </div>
                          )}
                        </div>
                      ))
                    )}
                  </div>
                </div>
              </aside>
            )}
          </div>
        </>
      )}

      {/* ============================================================
          TAB 2: HANDS-OFF & PRIVACY LOCKS
          ============================================================ */}
      {tab === "controls" && (
        <div className="sky-page">
          <div className="sky-lock-grid">
            <div className={`sky-color-card ${exposure?.permissions.messagesReadAllowAll ? "bg-coral" : "bg-mint"}`}>
              <div>
                <h3>
                  {exposure?.permissions.messagesReadAllowAll ? (
                    <>Messages Read: All Chats Allowed</>
                  ) : (
                    <>Messages Read: Locked (Ask Per Chat)</>
                  )}
                </h3>
                <p>
                  {exposure?.permissions.messagesReadAllowAll
                    ? "Skydive may read all Apple Messages threads without asking."
                    : "Skydive must ask before reading a Messages conversation."}
                </p>
              </div>
              <button
                type="button"
                className="sky-solid-btn"
                disabled={busyAction !== null}
                onClick={() =>
                  void handleMessagesLock({ readAllowAll: !exposure?.permissions.messagesReadAllowAll })
                }
              >
                {exposure?.permissions.messagesReadAllowAll ? (
                  <>
                    <Lock size={13} /> Lock to Ask Per Chat
                  </>
                ) : (
                  <>
                    <Unlock size={13} /> Allow All Chats
                  </>
                )}
              </button>
            </div>

            <div className={`sky-color-card ${exposure?.permissions.messagesSendAllowAll ? "bg-coral" : "bg-mint"}`}>
              <div>
                <h3>
                  {exposure?.permissions.messagesSendAllowAll ? (
                    <>Messages Send: Allowed Without Asking</>
                  ) : (
                    <>Messages Send: Locked</>
                  )}
                </h3>
                <p>
                  {exposure?.permissions.messagesSendAllowAll
                    ? "Skydive can send iMessages without per-chat confirmation."
                    : "Skydive cannot send to unapproved chats automatically."}
                </p>
              </div>
              <button
                type="button"
                className="sky-solid-btn"
                disabled={busyAction !== null}
                onClick={() =>
                  void handleMessagesLock({ sendAllowAll: !exposure?.permissions.messagesSendAllowAll })
                }
              >
                {exposure?.permissions.messagesSendAllowAll ? (
                  <>
                    <Lock size={13} /> Lock Send Permission
                  </>
                ) : (
                  <>
                    <Unlock size={13} /> Allow All Send
                  </>
                )}
              </button>
            </div>

            <div className="sky-color-card bg-periwinkle">
              <div>
                <h3>macOS System Permissions</h3>
                <p>
                  Jump straight to macOS Accessibility or Screen Recording whenever you want to audit or revoke
                  OS-level control.
                </p>
              </div>
              <div style={{ display: "flex", gap: 6, flexWrap: "wrap" }}>
                <button
                  type="button"
                  className="sky-solid-btn"
                  disabled={busyAction !== null}
                  onClick={() => void handleControl("open_accessibility")}
                >
                  <Sliders size={12} /> Accessibility
                </button>
                <button
                  type="button"
                  className="sky-solid-btn"
                  disabled={busyAction !== null}
                  onClick={() => void handleControl("open_screen_recording")}
                >
                  <Shield size={12} /> Screen Recording
                </button>
              </div>
            </div>
          </div>

          <div className="sky-section-head">
            <div>
              <h3>Per-App Hands-Off Control Board ({unifiedApps.length} apps)</h3>
              <div className="sky-section-sub">
                Flip any app (like OBS Studio or Chrome) to <strong>Guide Only</strong> to revoke its bundle ID in{" "}
                <code className="mono">ComputerUseAppApprovals.json</code>, or hide apps in{" "}
                <code className="mono">~/.codex/skysight/settings.json</code>. Click <strong>Restart</strong> above if
                your running Skydive session caches approvals in memory.
              </div>
            </div>
            <form
              className="sky-add-bundle"
              onSubmit={(e) => {
                e.preventDefault();
                const bid = manualBundleId.trim();
                if (!bid) return;
                void handleToggleBlock(bid, true).then(() => setManualBundleId(""));
              }}
            >
              <input
                type="text"
                value={manualBundleId}
                onChange={(e) => setManualBundleId(e.target.value)}
                placeholder="Hide bundle ID (e.g. com.agilebits.onepassword7)"
              />
              <button type="submit" className="sky-page-btn" disabled={!manualBundleId.trim() || busyAction !== null}>
                <EyeOff size={12} /> Hide from Skysight
              </button>
            </form>
          </div>

          {exposureLoading && !exposure ? (
            <div className="sky-empty">Loading app approvals and Skysight list...</div>
          ) : (
            <div className="sky-app-list">
              {unifiedApps.map((app) => (
                <div
                  key={app.bundleId}
                  className={`sky-app-row ${app.blocked ? "is-blocked" : app.approved ? "is-hands-on" : "is-guide-only"}`}
                >
                  <span className="sky-app-name">{app.name}</span>
                  <span className="sky-app-bid mono">{app.bundleId}</span>
                  <span className="sky-app-ev mono">{fmtNum(app.events)} obs</span>
                  <button
                    type="button"
                    className={`sky-toggle-btn ${app.approved ? "" : "is-soft"}`}
                    disabled={busyAction !== null}
                    onClick={() => void handleToggleAppApproval(app.bundleId, !app.approved)}
                    title={
                      app.approved
                        ? "Click to revoke clicks and switch this app to Guide Only"
                        : "Click to allow Skydive to control this app"
                    }
                  >
                    <Hand size={12} />
                    {app.approved ? "Hands-On (Can Click)" : "Guide Only (Hands-Off)"}
                  </button>
                  <button
                    type="button"
                    className={`sky-toggle-btn ${app.blocked ? "" : "is-soft"}`}
                    disabled={busyAction !== null}
                    onClick={() => void handleToggleBlock(app.bundleId, !app.blocked)}
                  >
                    {app.blocked ? <EyeOff size={12} /> : <Eye size={12} />}
                    {app.blocked ? "Hidden from Skysight" : "Visible to Skysight"}
                  </button>
                </div>
              ))}
            </div>
          )}

          {exposure && exposure.skysight.recentEvents.length > 0 && (
            <>
              <div className="sky-section-head">
                <div>
                  <h3>Recent Mac-Wide Skysight Observations ({fmtNum(exposure.skysight.totalEvents)} total)</h3>
                  <div className="sky-section-sub">{exposure.provenanceNote}</div>
                </div>
              </div>
              <div className="sky-timeline">
                {exposure.skysight.recentEvents.slice(0, 25).map((ev) => (
                  <div key={ev.recordId} className="sky-tl-item">
                    <div className="sky-tl-head">
                      <span style={{ display: "inline-flex", alignItems: "center", gap: 8 }}>
                        <span className="sky-kind-tag k-reasoning">{ev.kind}</span>
                        <strong>{ev.appName}</strong>
                        <span className="mono" style={{ fontSize: 11, color: "var(--ink2)" }}>
                          {fmtTimeSec(ev.timestampUtc)}
                        </span>
                      </span>
                      <button
                        type="button"
                        className="sky-inspect-link"
                        onClick={() => void openRawRecord("skysight_event", ev.recordId)}
                      >
                        Raw Event
                      </button>
                    </div>
                    {(ev.windowTitle || ev.targetSummary || ev.url) && (
                      <div style={{ fontSize: 12, color: "var(--ink2)", wordBreak: "break-word" }}>
                        {ev.windowTitle || ev.targetSummary || ev.url}
                      </div>
                    )}
                  </div>
                ))}
              </div>
            </>
          )}
        </div>
      )}

      {/* ============================================================
          TAB 3: UNLINKED HISTORY RECORDS
          ============================================================ */}
      {tab === "unlinked" && (
        <div className="sky-page">
          <div className="sky-banner">
            <span>
              {fmtNum(unlinkedTotal)} records in primary.sqlite3 have no task_id link. Review their expiration dates and back up any records you want to keep.
            </span>
            <div style={{ display: "flex", gap: 6 }}>
              {["all", "user_text", "reasoning", "command", "command_result"].map((k) => (
                <button
                  key={k}
                  type="button"
                  className={`sky-solid-btn`}
                  style={{
                    height: 24,
                    padding: "0 9px",
                    fontSize: 11,
                    opacity: unlinkedKind === k ? 1 : 0.65,
                  }}
                  onClick={() => setUnlinkedKind(k)}
                >
                  {k === "all" ? "All" : k}
                </button>
              ))}
            </div>
          </div>

          {unlinkedLoading ? (
            <div className="sky-empty">Loading unlinked records...</div>
          ) : (
            <div className="sky-timeline">
              {unlinkedItems.map((item) => (
                <div key={item.id} className="sky-tl-item">
                  <div className="sky-tl-head">
                    <span style={{ display: "inline-flex", alignItems: "center", gap: 8 }}>
                      <span className={`sky-kind-tag k-${item.kind}`}>{item.kind}</span>
                      <span className="mono" style={{ fontSize: 11, color: "var(--ink2)" }}>
                        {fmtTimeSec(item.createdUtc)} · {item.id.slice(0, 14)}
                      </span>
                    </span>
                    <span style={{ display: "inline-flex", alignItems: "center", gap: 8 }}>
                      <span className="mono" style={{ fontSize: 11, color: "var(--ink2)" }}>
                        {fmtHoursLeft(item.hoursRemaining)}
                      </span>
                      <button
                        type="button"
                        className="sky-inspect-link"
                        onClick={() => void openRawRecord("history_item", item.id)}
                      >
                        {item.sealed ? "Verbatim Ciphertext" : "Raw JSON"}
                      </button>
                    </span>
                  </div>
                  {item.textPreview ? (
                    <div style={{ fontSize: 12.5, lineHeight: 1.45 }}>
                      {item.textPreview}
                      {item.textTruncated && (
                        <span className="sky-trunc-note mono">
                          {" "}
                          ... ({fmtNum(item.textFullChars)} chars total){" "}
                          <button
                            type="button"
                            className="sky-inspect-link"
                            onClick={() => void openRawRecord("history_item", item.id)}
                          >
                            View full text
                          </button>
                        </span>
                      )}
                    </div>
                  ) : (
                    <div className="mono" style={{ fontSize: 11, color: "var(--ink2)" }}>
                      Sealed · {fmtNum(item.ciphertextBytes)} B · sha256 {item.ciphertextSha256?.slice(0, 14)}
                    </div>
                  )}
                </div>
              ))}
              {unlinkedHasMore && (
                <div className="sky-pager-bar">
                  <span className="mono">
                    Showing {fmtNum(unlinkedItems.length)} of {fmtNum(unlinkedTotal)} unlinked records
                  </span>
                  <button
                    type="button"
                    className="sky-page-btn"
                    disabled={loadingMoreUnlinked}
                    onClick={() => void loadMoreUnlinked()}
                  >
                    {loadingMoreUnlinked ? "Loading..." : "Load more"}
                  </button>
                </div>
              )}
            </div>
          )}
        </div>
      )}

      {/* ============================================================
          TAB 4: PASS-THROUGH COVERAGE & RETENTION SUMMARY
          ============================================================ */}
      {tab === "audit" && (
        <div className="sky-page">
          <div className="sky-lock-grid">
            <div className={`sky-color-card ${transport?.loggerRunning ? "bg-mint" : "bg-butter"}`}>
              <div>
                <h3>127.0.0.1 Pass-Through Logger</h3>
                <p>
                  {transport?.loggerRunning
                    ? `Active on ${transport.baseUrl}. Captured ${fmtNum(transport.requestsCaptured)} total requests (${fmtNum(
                        transport.skydiveMatchesCaptured
                      )} Skydive/CUA matches). Upstream TLS verification intact.`
                    : "Stopped. Start to log Codex CUA and OpenAI API calls over localhost without weakening TLS."}
                </p>
              </div>
              <button
                type="button"
                className="sky-solid-btn"
                disabled={busyAction !== null}
                onClick={() => void handleTogglePassthrough(!transport?.loggerRunning)}
              >
                {transport?.loggerRunning ? "Stop Pass-Through" : "Start Pass-Through"}
              </button>
            </div>

            <div className={`sky-color-card ${backup?.backedUp ? "bg-mint" : "bg-coral"}`}>
              <div>
                <h3>Local Backup Before Expiry</h3>
                <p>
                  {backup?.latestSnapshot
                    ? `Latest local snapshot: ${backup.latestSnapshot.snapshot}. Earliest live expiry: ${fmtHoursLeft(
                        summary?.earliestHoursRemaining
                      )}.`
                    : `Not yet backed up. ${fmtNum(summary?.retentionBuckets?.["7d"])} records expire after 7 days.`}
                </p>
              </div>
              <button
                type="button"
                className="sky-solid-btn"
                disabled={!isInstalled || busyAction !== null}
                onClick={() => void handleBackupNow()}
                title={isInstalled ? "Run an immediate Skydive and Skysight snapshot" : "Skydive is not installed on this Mac"}
              >
                <Database size={13} /> {busyAction === "backup" ? "Running Snapshot..." : "Run Snapshot Now"}
              </button>
            </div>

            <div className="sky-color-card bg-periwinkle">
              <div>
                <h3>Trace Integrity</h3>
                <p>
                  {fmtNum(audit?.sealedOpaqueRecordsCount)} sealed ciphertext records preserved 100% verbatim with
                  SHA-256 digests and exact locators. Nothing is dropped, and TLS verification stays on.
                </p>
              </div>
              <div className="mono" style={{ fontSize: 11.5, fontWeight: 700 }}>
                <ShieldAlert size={12} style={{ verticalAlign: "-2px", marginRight: 4 }} />
                INV-01..06 intact · TLS intact: {audit?.tlsVerificationIntact ? "YES" : "NO"}
              </div>
            </div>
          </div>

          <div className="sky-section-head">
            <h3>Transport Coverage Matrix</h3>
            <span className="sky-section-sub">Explicitly separates recorded, observed, pass-through, and unobserved streams.</span>
          </div>

          <div className="sky-lane-list">
            {(transport?.lanes || []).map((lane) => (
              <div key={lane.id} className={`sky-lane-row st-${lane.status}`}>
                <strong style={{ fontSize: 13 }}>{lane.label}</strong>
                <span className="mono" style={{ fontSize: 11, fontWeight: 800, textTransform: "uppercase" }}>
                  {lane.status.replace(/_/g, " ")}
                </span>
                <span style={{ fontSize: 12 }}>{lane.detail}</span>
              </div>
            ))}
          </div>

          {audit && (
            <>
              <div className="sky-section-head">
                <h3>Six-Point Coverage &amp; Retention Check</h3>
              </div>
              <div className="sky-audit-grid">
                <div className="sky-color-card bg-butter">
                  <h3>Hidden Tasks ({audit.hiddenTasksPct}%)</h3>
                  <p>{fmtNum(audit.hiddenTasksCount)} tasks carry Skydive's hidden flag. Insights lists them here.</p>
                </div>
                <div className="sky-color-card bg-coral">
                  <h3>7-Day Expiring Pool</h3>
                  <p>
                    {fmtNum(audit.expiring7dCount)} records expire in 7d; {fmtNum(audit.expiring30dCount)} in 30d.
                  </p>
                </div>
                <div className="sky-color-card bg-periwinkle">
                  <h3>Skysight Filtered Events</h3>
                  <p>{fmtNum(audit.skysightSuppressedCount)} desktop events counted as suppressedEventCount in Skysight segment metadata.</p>
                </div>
              </div>
            </>
          )}

          {transport?.loggerRunning && transport.setupSnippets ? (
            <div style={{ display: "flex", flexDirection: "column", gap: 8 }}>
              <div className="sky-section-head">
                <div>
                  <h3>Process-Scoped Pass-Through Snippets</h3>
                  {transport.transportCaveat && <div className="sky-section-sub">{transport.transportCaveat}</div>}
                </div>
                <button
                  type="button"
                  className="sky-page-btn"
                  onClick={() => copyText("codex", transport.setupSnippets?.codexChatgpt || "")}
                >
                  <Copy size={12} /> {copiedKey === "codex" ? "Copied Codex CLI" : "Copy Codex CLI"}
                </button>
              </div>
              <pre className="sky-snippet-pre mono">{transport.setupSnippets.codexChatgpt}</pre>
            </div>
          ) : (
            <div className="sky-section-sub">
              Start the 127.0.0.1 pass-through logger above to generate a live loopback command snippet.
              {transport?.transportCaveat ? ` ${transport.transportCaveat}` : ""}
            </div>
          )}
        </div>
      )}

      {/* ============================================================
          VERBATIM RAW RECORD / CIPHERTEXT MODAL
          ============================================================ */}
      {(rawModal || rawLoading) && (
        <div className="sky-modal-bg" role="dialog" aria-modal="true" onClick={() => setRawModal(null)}>
          <div className="sky-modal" onClick={(e) => e.stopPropagation()}>
            <div className="sky-modal-head">
              <div className="mono" style={{ fontSize: 12, fontWeight: 700 }}>
                {rawLoading
                  ? "Loading verbatim record..."
                  : `${rawModal?.recordKind.toUpperCase()} · ${rawModal?.locator}`}
              </div>
              <div style={{ display: "flex", gap: 8 }}>
                {rawModal && (
                  <button
                    type="button"
                    className="sky-stage-btn is-mint"
                    onClick={() => copyText("raw", rawModal.rawJson || rawModal.ciphertext || "")}
                  >
                    <Copy size={12} /> {copiedKey === "raw" ? "Copied" : "Copy Verbatim"}
                  </button>
                )}
                <button
                  type="button"
                  className="sky-stage-btn"
                  onClick={() => setRawModal(null)}
                  aria-label="Close modal"
                >
                  <X size={13} />
                </button>
              </div>
            </div>
            <div className="sky-modal-body">
              {rawModal && (
                <>
                  <div className="mono" style={{ fontSize: 11, color: "var(--ink2)" }}>
                    Provenance: <strong>{rawModal.provenance}</strong>
                    {rawModal.rawSha256 ? ` · raw sha256: ${rawModal.rawSha256}` : ""}
                    {rawModal.ciphertextSha256 ? ` · ciphertext sha256: ${rawModal.ciphertextSha256}` : ""}
                  </div>
                  <pre className="sky-modal-pre mono">
                    {rawModal.rawJson || rawModal.ciphertext || JSON.stringify(rawModal.parsed, null, 2)}
                  </pre>
                </>
              )}
            </div>
          </div>
        </div>
      )}
    </div>
  );
};
