import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { AnimatePresence, motion } from "motion/react";
import { ArrowUp, Boxes, Check, Copy, Lock, LockOpen, Paperclip, RefreshCw, Sparkles, X } from "lucide-react";
import {
  fetchIntegrity,
  fetchLiveRunStatus,
  fetchTeamupPreflight,
  launchTeamupRun,
  postWatcherDraft,
  startLiveChat,
  toggleContextMode,
  togglePassthrough,
} from "../api";
import { PROVIDER_FAMILIES, PROVIDER_ORDER, familyOfProduct, shortModelTag } from "../brandAssets";
import type {
  ContextModeStatus,
  IntegrityTierStatus,
  LaunchParticipantSpec,
  PreflightProvider,
  PreflightRepoOption,
  TeamupPreflightResponse,
} from "../types";
import { chatProviderName, recipientPlaceholder } from "./Shell";
import { fmtNum } from "./Stamps";
import { EffortPips, TenFourEffortCard } from "./TenFourEffortControl";
import { Tip } from "./Tooltip";

interface ChatSeed {
  text: string;
  recipients: string[];
  nonce: number;
  autoSend?: boolean;
  note?: string;
}

interface Props {
  /** A message typed in the bottom dock. New Chat takes it over and sends it once preflight passes. */
  seed?: ChatSeed | null;
  onSeedConsumed?: () => void;
  onLaunched: (rootId: string, runId?: string) => void;
  onStandardChatStarted?: (paneId: string) => void;
  onOpenRuns?: () => void;
  onQueryMs?: (ms: number) => void;
}

interface ParticipantDraft {
  id: string;
  label: string;
  selected: boolean;
  available: boolean;
  supportedInTeamup: boolean;
  supportsFastMode: boolean;
  defaultFastMode: boolean;
  fastMode: boolean;
  fastModeEdited: boolean;
  authStatus: string;
  detail: string;
  role: string;
  defaultModel: string;
  requestedModel: string;
  modelEdited: boolean;
  models: string[];
  efforts: string[];
  modelEfforts: Record<string, string[]>;
  defaultEffort: string;
  effort: string;
  effortEdited: boolean;
  accessMode: "read_only" | "worktree";
  worktreeName: string;
  assignmentBrief: string;
  writableScope: string;
}

/** Shown only until the live preflight answers; the server list replaces it. */
const DEFAULT_PROVIDERS: PreflightProvider[] = [
  {
    id: "claude",
    label: "Claude Code",
    available: true,
    supportedInTeamup: true,
    supportsFastMode: false,
    defaultFastMode: false,
    authStatus: "unchecked",
    detail: "Waiting for preflight",
    defaultModel: "claude-fable-5-2",
    defaultEffort: "max",
    models: ["claude-fable-5-2", "claude-opus-5-5", "claude-sonnet-5-2"],
    efforts: ["max", "xhigh", "high", "medium", "low"],
  },
  {
    id: "codex",
    label: "Codex",
    available: true,
    supportedInTeamup: true,
    supportsFastMode: true,
    defaultFastMode: false,
    authStatus: "unchecked",
    detail: "Waiting for preflight",
    defaultModel: "gpt-6.3-astra",
    defaultEffort: "max",
    models: ["gpt-6.3-astra", "gpt-6.2-astra"],
    efforts: ["persistent", "ultra", "max", "xhigh", "high", "medium", "low"],
    modelEfforts: {
      "gpt-6.3-astra": ["persistent", "ultra", "max", "xhigh", "high", "medium", "low"],
      "gpt-6.2-astra": ["ultra", "max", "xhigh", "high", "medium", "low"],
    },
  },
  {
    id: "agy",
    label: "Antigravity (Gemini)",
    available: true,
    supportedInTeamup: true,
    supportsFastMode: false,
    defaultFastMode: false,
    authStatus: "unchecked",
    detail: "Waiting for preflight",
    defaultModel: "gemini-4-neon-xhigh",
    defaultEffort: "xhigh",
    models: ["gemini-4-neon-xhigh", "gemini-4-neon-high", "gemini-4-hydrogen-tiered-high"],
    efforts: ["max", "xhigh", "high", "medium", "low"],
  },
  {
    id: "hermes",
    label: "Hermes",
    available: true,
    supportedInTeamup: false,
    supportsFastMode: false,
    defaultFastMode: false,
    authStatus: "unchecked",
    detail: "Standard chat via Herdr",
    defaultModel: "claude-fable-5-2",
    defaultEffort: "high",
    models: ["claude-fable-5-2", "claude-opus-5-5", "gpt-6.2-astra", "gemini-4-neon", "grok-4.7"],
    efforts: ["ultra", "max", "xhigh", "high", "medium", "low"],
  },
];

function effortsForModel(p: Pick<ParticipantDraft, "efforts" | "modelEfforts">, model: string): string[] {
  const byModel = p.modelEfforts?.[model];
  return byModel && byModel.length > 0 ? byModel : p.efforts;
}

const DEFAULT_ROLES: Record<string, string> = {
  claude: "Orchestrator",
  codex: "Reader audit",
  agy: "Coverage",
  gemini: "Coverage",
  hermes: "Optional",
};

const DEFAULT_WORKTREES: Record<string, string> = {
  claude: "tf-lead",
  codex: "tf-reader",
  agy: "tf-coverage",
  gemini: "tf-coverage",
  hermes: "Unbound",
};

function makeUniqueWorktreeName(providerId: string): string {
  const base = DEFAULT_WORKTREES[providerId] || `tf-${providerId}`;
  if (base === "Unbound") return base;
  const now = new Date();
  const stamp = `${String(now.getMonth() + 1).padStart(2, "0")}${String(now.getDate()).padStart(2, "0")}-${String(now.getHours()).padStart(2, "0")}${String(now.getMinutes()).padStart(2, "0")}`;
  const rand = Math.random().toString(36).slice(2, 6);
  return `${base}-${stamp}-${rand}`;
}

function normalizeRepos(raw: Array<string | PreflightRepoOption> | undefined, current: string): PreflightRepoOption[] {
  const out: PreflightRepoOption[] = [];
  const seen = new Set<string>();
  const add = (path: string, name?: string, branch?: string) => {
    if (!path || seen.has(path)) return;
    seen.add(path);
    const derivedName = name || path.split("/").filter(Boolean).pop() || path;
    out.push({ path, name: derivedName, branch });
  };
  for (const item of raw || []) {
    if (typeof item === "string") add(item);
    else if (item?.path) add(item.path, item.name, item.branch);
  }
  if (current) add(current);
  return out;
}

function authTone(status: string, available: boolean): "jade" | "brass" | "idle" {
  if (!available) return "idle";
  const s = (status || "").toLowerCase();
  if (s === "cached" || s === "ok" || s === "authenticated" || s === "ready") return "jade";
  return "brass";
}

function authLabel(status: string, available: boolean): string {
  if (!available) return status ? status.charAt(0).toUpperCase() + status.slice(1) : "Unavailable";
  if (!status) return "Ready";
  return status.charAt(0).toUpperCase() + status.slice(1);
}

function pickStrongestEffort(efforts: string[]): string {
  for (const pref of ["max", "xhigh", "high", "medium"]) {
    if (efforts.includes(pref)) return pref;
  }
  return efforts[efforts.length - 1] || "high";
}

function buildDrafts(providers: PreflightProvider[], prev: ParticipantDraft[]): ParticipantDraft[] {
  const prevById = new Map(prev.map((p) => [p.id, p]));
  const list = providers.length > 0 ? providers : DEFAULT_PROVIDERS;
  return list.map((p, idx) => {
    const old = prevById.get(p.id);
    const models =
      p.models && p.models.length > 0
        ? p.models
        : p.defaultModel
        ? [p.defaultModel]
        : [p.available ? "default" : "Unavailable"];
    const efforts = p.efforts && p.efforts.length > 0 ? p.efforts : [p.available ? "max" : "unknown"];
    const modelEfforts = p.modelEfforts || {};
    const serverDefaultModel =
      p.defaultModel && models.includes(p.defaultModel) ? p.defaultModel : models[0];
    const nextModel =
      old?.modelEdited && old.requestedModel && models.includes(old.requestedModel)
        ? old.requestedModel
        : serverDefaultModel;
    const activeModelEfforts =
      modelEfforts[nextModel] && modelEfforts[nextModel].length > 0 ? modelEfforts[nextModel] : efforts;
    const serverDefaultEffort =
      p.defaultEffort && activeModelEfforts.includes(p.defaultEffort)
        ? p.defaultEffort
        : pickStrongestEffort(activeModelEfforts);
    const nextEffort =
      old?.effortEdited && old.effort && activeModelEfforts.includes(old.effort)
        ? old.effort
        : serverDefaultEffort;
    const supportsFastMode = Boolean(p.supportsFastMode);
    const serverDefaultFast = supportsFastMode && Boolean(p.defaultFastMode);
    const nextFastMode =
      supportsFastMode && old?.fastModeEdited ? Boolean(old.fastMode) : serverDefaultFast;
    const supportedInTeamup = p.supportedInTeamup ?? p.id !== "hermes";
    return {
      id: p.id,
      label: p.label || p.id,
      // Default to ONE selected model (standard chat). Adding a 2nd model escalates to Teamup.
      selected: old ? old.selected && p.available : p.available && idx === 0,
      available: p.available,
      supportedInTeamup,
      supportsFastMode,
      defaultFastMode: serverDefaultFast,
      fastMode: nextFastMode,
      fastModeEdited: Boolean(old?.fastModeEdited),
      authStatus: p.authStatus || (p.available ? "cached" : "unavailable"),
      detail: p.detail || "",
      role: old?.role || DEFAULT_ROLES[p.id] || "Reviewer",
      defaultModel: serverDefaultModel,
      requestedModel: nextModel,
      modelEdited: Boolean(old?.modelEdited),
      models,
      defaultEffort: serverDefaultEffort,
      effort: nextEffort,
      effortEdited: Boolean(old?.effortEdited),
      efforts,
      modelEfforts,
      accessMode: old?.accessMode || "read_only",
      worktreeName: old?.worktreeName || makeUniqueWorktreeName(p.id),
      assignmentBrief: old?.assignmentBrief || "",
      writableScope: old?.writableScope || "",
    };
  });
}

function tierIsOn(status: string): boolean {
  const s = (status || "").toLowerCase();
  return s === "active" || s === "verified" || s === "running" || s === "armed";
}

/** The optional tool that a send to this many agents needs and this machine lacks, if any. */
function missingLauncher(
  launcher: TeamupPreflightResponse["chatLauncher"],
  agentCount: number
): "herdr" | "teamup" | null {
  if (!launcher) return null;
  if (agentCount > 1) return launcher.teamupAvailable ? null : "teamup";
  return launcher.herdrAvailable ? null : "herdr";
}

const KEPT_IN_BOX = "Your message is in the box. Copy prompt takes it to any terminal or chat app.";

/** Shows a path under the home folder as ~/..., so the account name stays off the screen. */
function shortHomePath(path: string): string {
  return path.replace(/^\/(?:Users|home)\/[^/]+(?=\/|$)/, "~");
}

export const NewTeamupView: React.FC<Props> = ({
  seed,
  onSeedConsumed,
  onLaunched,
  onStandardChatStarted,
  onOpenRuns,
  onQueryMs,
}) => {
  const [repoPath, setRepoPath] = useState("");
  const [preflight, setPreflight] = useState<TeamupPreflightResponse | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  const [openMode, setOpenMode] = useState(true);
  const [objective, setObjective] = useState("");
  const [orchestrator, setOrchestrator] = useState("claude");
  const [participants, setParticipants] = useState<ParticipantDraft[]>(() => buildDrafts(DEFAULT_PROVIDERS, []));

  const [enablePassthrough, setEnablePassthrough] = useState(true);
  const [togglingPt, setTogglingPt] = useState(false);
  const [enableContextMode, setEnableContextMode] = useState(true);
  const [togglingCm, setTogglingCm] = useState(false);
  const [launching, setLaunching] = useState(false);
  const [launchError, setLaunchError] = useState<string | null>(null);
  const [contextModalOpen, setContextModalOpen] = useState(false);

  const [settingsFor, setSettingsFor] = useState<string | null>(null);
  const [captureOpen, setCaptureOpen] = useState(false);
  const [tiers, setTiers] = useState<IntegrityTierStatus[] | null>(null);
  const [integrityContextMode, setIntegrityContextMode] = useState<ContextModeStatus | null>(null);
  const [tiersError, setTiersError] = useState<string | null>(null);
  const [attachNote, setAttachNote] = useState<string | null>(null);
  const [liveRun, setLiveRun] = useState<{ rootId: string; status: string } | null>(null);
  const [pendingSend, setPendingSend] = useState<{ nonce: number; recipients: string[] } | null>(null);
  const [seedNote, setSeedNote] = useState<string | null>(null);
  const [copyState, setCopyState] = useState<"idle" | "copied" | "failed">("idle");

  const textareaRef = useRef<HTMLTextAreaElement | null>(null);
  const fileRef = useRef<HTMLInputElement | null>(null);
  const stageRef = useRef<HTMLDivElement | null>(null);
  const captureRef = useRef<HTMLDivElement | null>(null);
  const lastDraftSentRef = useRef<string>("");
  const copyTimerRef = useRef<number | null>(null);

  // Capture allowlisted pre-send prompt drafts into draftEvents.jsonl for DPO edit-pair mining.
  useEffect(() => {
    const trimmed = objective.trim();
    if (!repoPath || trimmed.length < 20 || trimmed === lastDraftSentRef.current) return;
    const timer = window.setTimeout(() => {
      if (trimmed === lastDraftSentRef.current) return;
      lastDraftSentRef.current = trimmed;
      void postWatcherDraft({
        workspacePath: repoPath,
        artifactKey: "new_chat_objective",
        contentText: trimmed,
        surface: "tf_insights_new_chat",
        draftKind: "draft",
      }).catch(() => {});
    }, 1800);
    return () => window.clearTimeout(timer);
  }, [objective, repoPath]);

  const loadPreflight = useCallback(
    async (targetRepo: string, refresh = false, signal?: AbortSignal) => {
      setLoading(true);
      setError(null);
      setPreflight((prev) => (prev && targetRepo && prev.repoPath !== targetRepo ? null : prev));
      try {
        const res = await fetchTeamupPreflight(targetRepo || undefined, refresh, signal);
        setPreflight(res);
        if (typeof res.contextMode?.enabled === "boolean") {
          setEnableContextMode(res.contextMode.enabled);
        }
        if (res.repoPath && res.repoPath !== targetRepo) setRepoPath(res.repoPath);
        if (res.queryMs != null) onQueryMs?.(res.queryMs);
        setParticipants((prev) => buildDrafts(res.providers || DEFAULT_PROVIDERS, prev));
      } catch (e) {
        if ((e as Error).name !== "AbortError") {
          setPreflight(null);
          setError(`Preflight unavailable: ${String(e)}`);
        }
      } finally {
        if (!signal?.aborted) setLoading(false);
      }
    },
    [onQueryMs]
  );

  useEffect(() => {
    const ac = new AbortController();
    void loadPreflight(repoPath, false, ac.signal);
    return () => ac.abort();
  }, [repoPath, loadPreflight]);

  const loadTiers = useCallback((signal?: AbortSignal) => {
    fetchIntegrity(signal)
      .then((res) => {
        setTiers(res.fourTierStack || []);
        if (res.contextMode) {
          setIntegrityContextMode(res.contextMode);
          setEnableContextMode(res.contextMode.enabled);
        }
        setTiersError(null);
      })
      .catch((e) => {
        if ((e as Error).name !== "AbortError") setTiersError(String(e));
      });
  }, []);

  useEffect(() => {
    const ac = new AbortController();
    loadTiers(ac.signal);
    fetchLiveRunStatus("", ac.signal)
      .then((st) => {
        if (st.active && st.rootId) setLiveRun({ rootId: st.rootId, status: st.status });
      })
      .catch(() => {
        // No live run line when the status call fails; launch still works.
      });
    return () => ac.abort();
  }, [loadTiers]);

  // Take over a message typed in the bottom dock or handed off as a draft from Skydive.
  useEffect(() => {
    if (!seed) return;
    setObjective(seed.text);
    setLaunchError(null);
    if (seed.recipients.length > 0) {
      setParticipants((prev) =>
        prev.map((p) => ({ ...p, selected: p.available && seed.recipients.includes(p.id) }))
      );
      setOrchestrator(seed.recipients[0]);
    }
    if (seed.autoSend === false) {
      setPendingSend(null);
      setSeedNote(
        seed.note ||
          "Handoff loaded as a draft. Review the prompt, repo, agent, model, and effort, then click Send."
      );
    } else {
      setSeedNote(null);
      setPendingSend({ nonce: seed.nonce, recipients: seed.recipients });
    }
    onSeedConsumed?.();
  }, [seed, onSeedConsumed]);

  // Close popovers on Escape and outside clicks.
  useEffect(() => {
    if (!contextModalOpen && !settingsFor && !captureOpen) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key !== "Escape") return;
      setContextModalOpen(false);
      setSettingsFor(null);
      setCaptureOpen(false);
    };
    const onDown = (e: MouseEvent) => {
      const t = e.target as Node;
      if (settingsFor && stageRef.current && !stageRef.current.contains(t)) setSettingsFor(null);
      if (captureOpen && captureRef.current && !captureRef.current.contains(t)) setCaptureOpen(false);
    };
    window.addEventListener("keydown", onKey);
    window.addEventListener("mousedown", onDown);
    return () => {
      window.removeEventListener("keydown", onKey);
      window.removeEventListener("mousedown", onDown);
    };
  }, [contextModalOpen, settingsFor, captureOpen]);

  const repoOptions = useMemo(() => normalizeRepos(preflight?.allowedRepos, repoPath), [preflight, repoPath]);

  /* Fixed mascot order: Claude, Codex, Gemini, Hermes, then anything else the server offers. */
  const ordered = useMemo(
    () =>
      [...participants].sort(
        (a, b) =>
          PROVIDER_ORDER.indexOf(familyOfProduct(a.id)) - PROVIDER_ORDER.indexOf(familyOfProduct(b.id))
      ),
    [participants]
  );

  const activeParticipants = useMemo(() => ordered.filter((p) => p.selected && p.available), [ordered]);

  // The lead is always one of the lit agents.
  useEffect(() => {
    if (activeParticipants.length === 0) return;
    if (!activeParticipants.some((p) => p.id === orchestrator)) {
      setOrchestrator(activeParticipants[0].id);
    }
  }, [activeParticipants, orchestrator]);

  const leadParticipant = activeParticipants.find((p) => p.id === orchestrator) || activeParticipants[0];
  const solo = activeParticipants.length === 1;

  const handleToggleParticipant = (id: string) => {
    setPendingSend(null);
    setParticipants((prev) => {
      const p = prev.find((x) => x.id === id);
      if (!p || !p.available) return prev;

      // Solo-only agents (e.g. Hermes via Herdr) switch cleanly to solo Standard Chat in one click.
      if (!p.supportedInTeamup) {
        if (p.selected) return prev;
        setSeedNote(
          `${chatProviderName(p.id)} runs in Standard Chat via Herdr (multi-model Teamup supports Claude, Codex, and Gemini).`
        );
        return prev.map((x) => ({ ...x, selected: x.id === id }));
      }

      // Leaving a solo-only agent (Hermes) switches cleanly to the clicked Teamup-capable agent solo.
      const hasSoloOnlyLit = prev.some((x) => x.selected && x.available && !x.supportedInTeamup);
      if (hasSoloOnlyLit) {
        setSeedNote(null);
        return prev.map((x) => ({ ...x, selected: x.id === id }));
      }

      const lit = prev.filter((x) => x.selected && x.available).length;
      if (p.selected && lit <= 1) return prev; // one recipient always stays
      setSeedNote(null);
      return prev.map((x) => (x.id === id ? { ...x, selected: !x.selected } : x));
    });
  };

  const handlePromoteLead = (id: string) => {
    const p = participants.find((x) => x.id === id);
    if (!p || !p.available) return;
    setPendingSend(null);
    setParticipants((prev) => prev.map((x) => (x.id === id ? { ...x, selected: true } : x)));
    setOrchestrator(id);
  };

  const handlePatchParticipant = (id: string, patch: Partial<ParticipantDraft>) => {
    setParticipants((prev) => prev.map((p) => (p.id === id ? { ...p, ...patch } : p)));
  };

  const handleTogglePassthrough = async () => {
    const desired = !enablePassthrough;
    // Isolate per-run choice: turning off for this draft never stops the shared logger while another run may depend on it.
    setEnablePassthrough(desired);
    if (!desired) {
      return;
    }
    setTogglingPt(true);
    try {
      const st = await togglePassthrough(true);
      setPreflight((prev) => (prev ? { ...prev, passthrough: st } : prev));
    } catch {
      // The launch still carries the choice when the logger process cannot be reached now.
    } finally {
      setTogglingPt(false);
      loadTiers();
    }
  };

  const handleToggleContextMode = async () => {
    const desired = !enableContextMode;
    setEnableContextMode(desired);
    setTogglingCm(true);
    try {
      const st = await toggleContextMode(desired);
      setIntegrityContextMode(st);
      setPreflight((prev) => (prev ? { ...prev, contextMode: st } : prev));
    } catch {
      // Keep local preference if server is momentarily unavailable.
    } finally {
      setTogglingCm(false);
    }
  };

  const allReadOnly = activeParticipants.every((p) => p.accessMode === "read_only");
  const handleToggleLock = () => {
    const next: "read_only" | "worktree" = allReadOnly ? "worktree" : "read_only";
    setParticipants((prev) => prev.map((p) => (p.selected && p.available ? { ...p, accessMode: next } : p)));
  };

  const launcher = preflight?.chatLauncher;
  const activeLauncherGap = missingLauncher(launcher, activeParticipants.length);

  const handleLaunch = useCallback(async () => {
    const repoRequired = activeParticipants.length > 1;
    if (!objective.trim() || activeParticipants.length === 0 || launching || activeLauncherGap) return;
    if (repoRequired && !repoPath) return;
    setLaunching(true);
    setLaunchError(null);
    try {
      const cleanObjective = objective.trim();

      // 1 model selected -> Standard single-model interactive chat in Live (never a Teamup!)
      if (activeParticipants.length === 1) {
        const only = activeParticipants[0];
        const res = await startLiveChat({
          provider: only.id,
          objective: cleanObjective,
          repoPath,
          requestedModel: only.requestedModel,
          effort: only.effort,
          fastMode: only.supportsFastMode ? only.fastMode : undefined,
        });
        if (!res.ok) {
          setLaunchError(res.error || "Could not start standard chat");
          return;
        }
        lastDraftSentRef.current = cleanObjective;
        if (repoPath) {
          void postWatcherDraft({
            workspacePath: repoPath,
            artifactKey: "new_chat_objective",
            contentText: cleanObjective,
            surface: "tf_insights_new_chat",
            draftKind: "submitted",
          }).catch(() => {});
        }
        setObjective("");
        if (res.paneId && onStandardChatStarted) {
          onStandardChatStarted(res.paneId);
        }
        return;
      }

      // 2+ models selected -> Coordinated multi-agent Teamup run
      const specs: LaunchParticipantSpec[] = activeParticipants.map((p) => {
        const safeWt = (p.worktreeName || "").replace(/[^A-Za-z0-9._-]/g, "-") || `tf-${p.id}`;
        return {
          provider: p.id,
          role: p.id === orchestrator ? "Orchestrator" : p.role,
          requestedModel: p.requestedModel,
          effort: p.effort,
          accessMode: p.accessMode,
          worktreeName: p.accessMode === "worktree" ? safeWt : "",
          assignmentBrief: p.assignmentBrief.trim() || undefined,
          writableScope: p.accessMode === "worktree" ? p.writableScope.trim() || undefined : undefined,
        };
      });
      const res = await launchTeamupRun({
        repoPath,
        objective: cleanObjective,
        orchestrator,
        participants: specs,
        enablePassthrough,
        enableContextMode,
        openMode,
      });
      if (!res.ok) {
        setLaunchError(res.error || "Launch failed");
        return;
      }
      lastDraftSentRef.current = cleanObjective;
      void postWatcherDraft({
        workspacePath: repoPath,
        artifactKey: "new_chat_objective",
        contentText: cleanObjective,
        surface: "tf_insights_new_chat",
        draftKind: "submitted",
      }).catch(() => {});
      onLaunched(res.rootId, res.runId);
    } catch (e) {
      setLaunchError(String(e));
    } finally {
      setLaunching(false);
    }
  }, [
    objective,
    activeParticipants,
    launching,
    activeLauncherGap,
    repoPath,
    orchestrator,
    enablePassthrough,
    enableContextMode,
    openMode,
    onLaunched,
    onStandardChatStarted,
  ]);

  // A dock message sends itself once the live preflight confirms every chosen recipient.
  useEffect(() => {
    if (!pendingSend || loading) return;
    if (error || !preflight) {
      setPendingSend(null);
      setSeedNote("Preflight did not answer, so the message was not sent. Send it from here when ready.");
      return;
    }
    // Never send into a launch that this machine cannot run. The message stays in the box.
    const gap = missingLauncher(preflight.chatLauncher, pendingSend.recipients.length);
    if (gap) {
      setPendingSend(null);
      setSeedNote(
        gap === "herdr"
          ? `Nothing was sent. One-agent chat starts through the optional herdr CLI, and this machine does not have it. ${KEPT_IN_BOX}`
          : `Nothing was sent. Teamups run through the optional teamup CLI (TF_TEAMUP_TOOL_DIR), and it is not configured. ${KEPT_IN_BOX}`
      );
      return;
    }
    const missing = pendingSend.recipients.filter(
      (id) => !participants.some((p) => p.id === id && p.available)
    );
    if (missing.length > 0) {
      setPendingSend(null);
      const names = missing.map(chatProviderName).join(" and ");
      const needsTeamup = missing.every(
        (id) => participants.find((p) => p.id === id)?.authStatus === "missing_launcher"
      );
      setSeedNote(
        needsTeamup
          ? `Nothing was sent. Sign-in for ${names} is checked through the optional teamup CLI (TF_TEAMUP_TOOL_DIR), and it is not configured. ${KEPT_IN_BOX}`
          : `${names} cannot take messages right now, so nothing was sent. Review the recipients and send from here.`
      );
      return;
    }
    const lit = participants.filter((p) => p.selected && p.available).map((p) => p.id);
    const sameSet = lit.length === pendingSend.recipients.length && pendingSend.recipients.every((id) => lit.includes(id));
    if (!sameSet || !objective.trim()) {
      setPendingSend(null);
      return;
    }
    setPendingSend(null);
    void handleLaunch();
  }, [pendingSend, loading, error, preflight, participants, objective, handleLaunch]);

  useEffect(
    () => () => {
      if (copyTimerRef.current != null) window.clearTimeout(copyTimerRef.current);
    },
    []
  );

  const handleCopyPrompt = async () => {
    const text = objective.trim();
    if (!text) return;
    let ok = false;
    try {
      await navigator.clipboard.writeText(text);
      ok = true;
    } catch {
      // No clipboard access here. The note below says so, and the text stays selectable in the box.
    }
    setCopyState(ok ? "copied" : "failed");
    if (copyTimerRef.current != null) window.clearTimeout(copyTimerRef.current);
    copyTimerRef.current = window.setTimeout(() => setCopyState("idle"), 2400);
  };

  const handleAttach = async (files: FileList | null) => {
    if (!files || files.length === 0) return;
    const added: string[] = [];
    const skipped: string[] = [];
    let block = "";
    for (const f of Array.from(files)) {
      const text = await f.text();
      if (text.includes("\u0000")) {
        skipped.push(f.name);
        continue;
      }
      block += `\n\n--- ${f.name} ---\n${text}\n--- end ${f.name} ---`;
      added.push(`${f.name} (${fmtNum(text.length)} chars)`);
    }
    if (block) setObjective((prev) => `${prev}${block}`.replace(/^\n+/, ""));
    setAttachNote(
      [
        added.length > 0 ? `Added in full: ${added.join(", ")}.` : "",
        skipped.length > 0 ? `Not added (binary): ${skipped.join(", ")}.` : "",
      ]
        .filter(Boolean)
        .join(" ")
    );
    if (fileRef.current) fileRef.current.value = "";
  };

  // Grow the message field with its text, up to 320px.
  useEffect(() => {
    const el = textareaRef.current;
    if (!el) return;
    el.style.height = "auto";
    el.style.height = `${Math.min(320, Math.max(68, el.scrollHeight))}px`;
  }, [objective]);

  const ptStatus = preflight?.passthrough;
  const ptRunning = Boolean(ptStatus?.running);
  const cmStatus = preflight?.contextMode || integrityContextMode;
  const preflightMatchesRepo = Boolean(preflight && !error && preflight.repoPath === repoPath);
  const repoRequired = activeParticipants.length > 1;
  const canLaunch = Boolean(
    objective.trim() &&
      activeParticipants.length > 0 &&
      !launching &&
      (!repoRequired || repoPath) &&
      !loading &&
      preflightMatchesRepo &&
      !activeLauncherGap
  );
  const placeholder = recipientPlaceholder(
    [...(leadParticipant ? [leadParticipant] : []), ...activeParticipants.filter((p) => p.id !== leadParticipant?.id)].map(
      (p) => chatProviderName(p.id)
    )
  );
  const repoName = repoOptions.find((r) => r.path === repoPath)?.name || preflight?.repoName || "";
  const localChanges = preflight?.omittedLocalChangesCount ?? preflight?.dirtyCount;
  const settings = settingsFor ? participants.find((p) => p.id === settingsFor) || null : null;

  const herdrMissing = Boolean(launcher && !launcher.herdrAvailable);
  const teamupMissing = Boolean(launcher && !launcher.teamupAvailable);
  const hasPrompt = objective.trim().length > 0;
  const sendBlockedReason =
    activeLauncherGap === "herdr"
      ? `One-agent chat starts through the optional herdr CLI, and this machine does not have it. ${KEPT_IN_BOX}`
      : activeLauncherGap === "teamup"
      ? `Teamups run through the optional teamup CLI (TF_TEAMUP_TOOL_DIR), and it is not configured. ${KEPT_IN_BOX}`
      : null;

  const tierList: IntegrityTierStatus[] = tiers || [];
  const tierSummary = tierList.map((t) => `${t.tier} ${t.status}`).join(", ");

  return (
    <div className="nc">
      <div className="nc-center">
        <div className="nc-stage" ref={stageRef} role="group" aria-label="Agents. Click adds or removes one; double-click makes it the lead.">
          {ordered.map((p) => {
            const family = familyOfProduct(p.id);
            const info = PROVIDER_FAMILIES[family];
            const lit = p.selected && p.available;
            const isLead = lit && !solo && p.id === leadParticipant?.id;
            const name = chatProviderName(p.id);
            const activeEfforts = effortsForModel(p, p.requestedModel);
            return (
              <div
                key={p.id}
                className={`nc-slot ${lit ? "is-lit" : "is-dim"} ${isLead ? "is-lead" : ""} ${
                  p.available ? "" : "is-unavailable"
                }`}
                style={{ "--c": family === "hermes" ? "var(--nc-hermes)" : info.colorVar } as React.CSSProperties}
              >
                <button
                  type="button"
                  className="nc-mascot"
                  aria-pressed={lit}
                  aria-label={`${name}${isLead ? ", lead" : ""}${p.available ? "" : ", unavailable"}`}
                  title={
                    p.available
                      ? !p.supportedInTeamup
                        ? lit
                          ? `${name} selected for Standard Chat via Herdr.`
                          : `Switch to ${name} (Standard Chat via Herdr).`
                        : lit
                        ? solo
                          ? `${name} selected for standard chat. Click another agent to start a multi-model Teamup.`
                          : `${name}${isLead ? " leads" : " is in this Teamup"}. Click removes it; double-click makes it the lead.`
                        : `Add ${name} to launch a multi-model Teamup.`
                      : `${name} is unavailable: ${p.detail || authLabel(p.authStatus, false)}`
                  }
                  onClick={() => (p.available ? handleToggleParticipant(p.id) : setSettingsFor(p.id))}
                  onDoubleClick={() => {
                    if (p.supportedInTeamup) handlePromoteLead(p.id);
                  }}
                >
                  <span className="nc-disc">
                    {info.mascotSrc ? (
                      <img src={info.mascotSrc} alt="" draggable={false} />
                    ) : (
                      <Boxes size={44} strokeWidth={1.3} />
                    )}
                    {!p.available && <span className="nc-slash" aria-hidden="true" />}
                  </span>
                </button>
                {lit ? (
                  <button
                    type="button"
                    className="nc-caption"
                    aria-haspopup="dialog"
                    aria-expanded={settingsFor === p.id}
                    aria-label={`${name} settings: ${p.requestedModel}, ${p.effort} effort${p.fastMode ? ", fast mode on" : ""}`}
                    onClick={() => setSettingsFor((cur) => (cur === p.id ? null : p.id))}
                  >
                    <span className="mono nc-model">{shortModelTag(p.requestedModel)}</span>
                    <EffortPips efforts={activeEfforts} current={p.effort} fastMode={p.supportsFastMode && p.fastMode} />
                  </button>
                ) : (
                  <span className="nc-caption is-empty" aria-hidden="true" />
                )}

                <AnimatePresence>
                  {settings && settings.id === p.id && (
                    <TenFourEffortCard
                      providerId={p.id}
                      providerLabel={p.label}
                      available={p.available}
                      isLead={isLead}
                      isTeamup={!solo && p.supportedInTeamup}
                      models={p.models}
                      requestedModel={p.requestedModel}
                      defaultModel={p.defaultModel}
                      efforts={activeEfforts}
                      effort={p.effort}
                      defaultEffort={p.defaultEffort}
                      supportsFastMode={p.supportsFastMode}
                      fastMode={p.fastMode}
                      defaultFastMode={p.defaultFastMode}
                      role={p.role}
                      accessMode={p.accessMode}
                      worktreeName={p.worktreeName}
                      assignmentBrief={p.assignmentBrief}
                      writableScope={p.writableScope}
                      authTone={authTone(p.authStatus, p.available)}
                      authText={`${authLabel(p.authStatus, p.available)}${p.detail ? `. ${p.detail}` : ""}`}
                      onSelectModel={(model) => {
                        const nextEfforts = effortsForModel(p, model);
                        const clampedEffort = nextEfforts.includes(p.effort)
                          ? p.effort
                          : pickStrongestEffort(nextEfforts);
                        handlePatchParticipant(p.id, {
                          requestedModel: model,
                          modelEdited: true,
                          effort: clampedEffort,
                        });
                      }}
                      onSelectEffort={(ef) => handlePatchParticipant(p.id, { effort: ef, effortEdited: true })}
                      onToggleFastMode={() =>
                        handlePatchParticipant(p.id, { fastMode: !p.fastMode, fastModeEdited: true })
                      }
                      onResetDefaults={() =>
                        handlePatchParticipant(p.id, {
                          requestedModel: p.defaultModel,
                          modelEdited: false,
                          effort: p.defaultEffort,
                          effortEdited: false,
                          fastMode: p.defaultFastMode,
                          fastModeEdited: false,
                        })
                      }
                      onChangeRole={(role) => handlePatchParticipant(p.id, { role })}
                      onChangeAccess={(accessMode) => handlePatchParticipant(p.id, { accessMode })}
                      onChangeWorktree={(worktreeName) => handlePatchParticipant(p.id, { worktreeName })}
                      onChangeAssignmentBrief={(assignmentBrief) => handlePatchParticipant(p.id, { assignmentBrief })}
                      onChangeWritableScope={(writableScope) => handlePatchParticipant(p.id, { writableScope })}
                      onPromoteLead={() => handlePromoteLead(p.id)}
                      onClose={() => setSettingsFor(null)}
                    />
                  )}
                </AnimatePresence>
              </div>
            );
          })}
        </div>

        <div className={`nc-composer ${launching ? "is-busy" : ""}`}>
          <textarea
            id="nc-composer-input"
            ref={textareaRef}
            className="nc-input"
            value={objective}
            onChange={(e) => {
              setPendingSend(null);
              setObjective(e.target.value);
            }}
            onKeyDown={(e) => {
              if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing) {
                e.preventDefault();
                if (canLaunch) {
                  void handleLaunch();
                } else if (sendBlockedReason && hasPrompt) {
                  setSeedNote(sendBlockedReason);
                }
              }
            }}
            placeholder={placeholder}
            aria-label={placeholder}
            rows={2}
            autoFocus
          />
          <div className="nc-foot">
            <div className="nc-foot-left mono">
              <select
                className="nc-repo"
                value={repoPath}
                onChange={(e) => {
                  setPendingSend(null);
                  setRepoPath(e.target.value);
                }}
                aria-label="Repository"
                title={repoPath || "Repository"}
              >
                {repoOptions.length === 0 && <option value="">{loading ? "…" : "No repository"}</option>}
                {repoOptions.map((r) => (
                  <option key={r.path} value={r.path}>
                    {r.name}
                  </option>
                ))}
              </select>
              <button
                type="button"
                className="nc-branch"
                onClick={() => setContextModalOpen(true)}
                title={
                  preflight
                    ? `${preflight.branch} @ ${preflight.headSha}. ${fmtNum(localChanges ?? 0)} uncommitted local changes stay out of read-only checkouts. Click to review the launch context.`
                    : "Review the launch context"
                }
                aria-label={`Branch ${preflight?.branch || "unknown"}. Review launch context.`}
              >
                {preflight?.branch || (loading ? "…" : "Unknown")}
              </button>
              {repoName === "" && repoOptions.length > 0 && !loading && <span className="nc-warn">No repository</span>}
            </div>
            <div className="nc-foot-right">
              <span className={`nc-mode-pill mono ${solo ? "is-solo" : "is-teamup"}`}>
                {solo ? "Standard chat" : `Teamup · ${activeParticipants.length}`}
              </span>
              {!solo && (
                <Tip
                  title={openMode ? "Open brief" : "Strict contract"}
                  detail={
                    openMode
                      ? "Un-anchored brief for design, architecture, and early review passes. Click for the strict finding and proof contract."
                      : "Strict finding and proof contract on the run board. Click for an open brief."
                  }
                >
                  <button
                    type="button"
                    className={`tf-iconbtn ${openMode ? "" : "is-set"}`}
                    aria-pressed={!openMode}
                    aria-label={openMode ? "Open brief. Switch to strict contract." : "Strict contract. Switch to open brief."}
                    onClick={() => setOpenMode((v) => !v)}
                  >
                    <Sparkles size={15} strokeWidth={1.6} />
                  </button>
                </Tip>
              )}
              <Tip title="Attach text files" detail="Each file's full text is added to the message">
                <button type="button" className="tf-iconbtn" aria-label="Attach text files" onClick={() => fileRef.current?.click()}>
                  <Paperclip size={15} strokeWidth={1.6} />
                </button>
              </Tip>
              <input
                ref={fileRef}
                type="file"
                multiple
                hidden
                onChange={(e) => void handleAttach(e.target.files)}
              />
              <Tip
                title={allReadOnly ? "Read only" : "Worktrees allowed"}
                detail={
                  allReadOnly
                    ? "Every agent reads the committed base tree. Click to give each one an isolated worktree."
                    : "Agents with worktree access write in isolated branch worktrees. Click to make the whole run read only."
                }
              >
                <button
                  type="button"
                  className={`tf-iconbtn ${allReadOnly ? "" : "is-set"}`}
                  aria-pressed={allReadOnly}
                  aria-label={allReadOnly ? "Read only for the whole run" : "Worktrees allowed"}
                  onClick={handleToggleLock}
                >
                  {allReadOnly ? <Lock size={15} strokeWidth={1.6} /> : <LockOpen size={15} strokeWidth={1.6} />}
                </button>
              </Tip>
              <Tip title="Copy prompt" detail="Copies the message to paste into any terminal or chat app">
                <button
                  type="button"
                  className="tf-iconbtn"
                  aria-label="Copy prompt"
                  disabled={!hasPrompt}
                  onClick={() => void handleCopyPrompt()}
                >
                  {copyState === "copied" ? (
                    <Check size={15} strokeWidth={1.6} />
                  ) : (
                    <Copy size={15} strokeWidth={1.6} />
                  )}
                </button>
              </Tip>
              <button
                type="button"
                className="tf-send"
                disabled={!canLaunch}
                onClick={() => void handleLaunch()}
                aria-label={launching ? "Sending" : solo ? "Send" : "Send to the team"}
                title={
                  sendBlockedReason ||
                  (launching ? "Sending" : "Send (Return)")
                }
              >
                <ArrowUp size={16} strokeWidth={2} />
              </button>
            </div>
          </div>
        </div>

        <div className="nc-under">
          <div className="nc-capture" ref={captureRef}>
            <button
              type="button"
              className="nc-capture-btn"
              aria-haspopup="dialog"
              aria-expanded={captureOpen}
              aria-label={`Capture tiers: ${tierSummary || "loading"}`}
              title={tierSummary || "Capture tiers"}
              onClick={() => setCaptureOpen((v) => !v)}
            >
              <span className="nc-tiers" aria-hidden="true">
                {(tierList.length > 0 ? tierList : [null, null, null, null]).map((t, i) => (
                  <i key={i} className={t ? (tierIsOn(t.status) ? "is-on" : "is-off") : "is-unknown"} />
                ))}
              </span>
              <span>Capture</span>
            </button>
            {captureOpen && (
              <div className="tf-popover nc-capture-pop" role="dialog" aria-label="Capture tiers">
                <div className="tf-popover-title">Capture tiers</div>
                {tiersError && <div className="tf-note is-error" style={{ padding: 0 }}>Status unavailable: {tiersError}</div>}
                {tierList.map((t) => (
                  <div key={t.tier} className="nc-tier-row">
                    <span className="nc-tiers" aria-hidden="true">
                      <i className={tierIsOn(t.status) ? "is-on" : "is-off"} />
                    </span>
                    <div>
                      <div className="nc-tier-name">
                        <span className="mono">{t.tier}</span> {t.name} <span className="mono muted">{t.status}</span>
                      </div>
                      <div className="nc-tier-detail">{t.detail}</div>
                    </div>
                  </div>
                ))}
                <div className="nc-tier-detail">
                  Preserves --output-format stream-json --include-partial-messages, Claude showThinkingSummaries, and Codex model_reasoning_summary detailed.
                </div>
                <div className="nc-pt">
                  <button
                    type="button"
                    role="switch"
                    aria-checked={enablePassthrough}
                    className={`nc-switch ${enablePassthrough ? "is-on" : ""}`}
                    disabled={togglingPt}
                    onClick={() => void handleTogglePassthrough()}
                    aria-label="Tier 1 local API pass-through logger for this run"
                  >
                    <i />
                  </button>
                  <div>
                    <div className="nc-tier-name">Tier 1 pass-through for this run</div>
                    <div className="nc-tier-detail">
                      {ptRunning && ptStatus?.baseUrl
                        ? `Running at ${ptStatus.baseUrl}. ${fmtNum(ptStatus.requestsCaptured)} requests captured.`
                        : enablePassthrough
                        ? "Starts with the run on 127.0.0.1 through ANTHROPIC_BASE_URL and OPENAI_BASE_URL. Upstream TLS verification stays on."
                        : "Off for this run. Tiers 2 to 4 still capture."}
                    </div>
                  </div>
                </div>
                <div className="nc-pt">
                  <button
                    type="button"
                    role="switch"
                    aria-checked={enableContextMode}
                    className={`nc-switch ${enableContextMode ? "is-on" : ""}`}
                    disabled={togglingCm}
                    onClick={() => void handleToggleContextMode()}
                    aria-label="Context Mode local sandbox and FTS5 compression (default on)"
                  >
                    <i />
                  </button>
                  <div>
                    <div className="nc-tier-name">
                      Context Mode{" "}
                      <span className="mono muted">
                        {cmStatus
                          ? `v${cmStatus.version} · ${cmStatus.activeAgentCount}/${cmStatus.totalAgents} CLIs`
                          : "default on"}
                      </span>
                    </div>
                    <div className="nc-tier-detail">
                      {cmStatus && cmStatus.stats.bytesSaved > 0
                        ? `Zero telemetry. Kept ${(cmStatus.stats.bytesSaved / 1024).toFixed(1)} KB out of context (${cmStatus.stats.savedPct.toFixed(1)}% saved across ${fmtNum(cmStatus.stats.calls)} calls); full outputs backed up to ~/.context-mode.`
                        : enableContextMode
                        ? "Default on under the hood. Routes large tool outputs to local SQLite FTS5 (~98% fewer context bytes) with zero telemetry and automatic lake backups."
                        : "Paused for Insights defaults. Global CLI hooks remain installed."}
                    </div>
                  </div>
                </div>
              </div>
            )}
          </div>

          <span className="nc-under-gap" />
          {liveRun && (
            <button type="button" className="tf-link nc-live" onClick={() => onOpenRuns?.()}>
              <span className="tf-dot is-jade" /> Run live ↗
            </button>
          )}
          <Tip title="Refresh preflight" detail="Re-check sign-ins and the repository. No paid model call.">
            <button
              type="button"
              className="tf-iconbtn"
              onClick={() => void loadPreflight(repoPath, true)}
              aria-label="Refresh preflight"
            >
              <RefreshCw size={14} strokeWidth={1.6} className={loading ? "nc-spin" : ""} />
            </button>
          </Tip>
        </div>

        {launcher && (herdrMissing || teamupMissing) && (
          <div className="nc-prereq" role="note" aria-label="Optional tools">
            <ul>
              {herdrMissing && (
                <li>
                  One-agent chat starts through the optional <code>herdr</code> CLI. This machine does not have it.
                </li>
              )}
              {teamupMissing && (
                <li>
                  Teamups and agent sign-in checks run through the optional <code>teamup</code> CLI. Set{" "}
                  <code>TF_TEAMUP_TOOL_DIR</code> to the folder that holds <code>teamup.py</code>.
                </li>
              )}
              {launcher.allowedRepoRoots.length > 0 && (
                <li>
                  Repositories outside <code>{launcher.allowedRepoRoots.map(shortHomePath).join(", ")}</code> need{" "}
                  <code>TF_ALLOWED_REPO_ROOTS</code>.
                </li>
              )}
            </ul>
            <div className="nc-prereq-foot">
              <span>The message can go to any terminal or chat app.</span>
              <button type="button" className="tf-link" disabled={!hasPrompt} onClick={() => void handleCopyPrompt()}>
                Copy prompt
              </button>
            </div>
          </div>
        )}

        <div className="nc-notes" aria-live="polite">
          {copyState === "copied" && <div className="nc-note">Prompt copied.</div>}
          {copyState === "failed" && (
            <div className="nc-note is-warn">The browser blocked the copy. Select the message and copy it by hand.</div>
          )}
          {launching && <div className="nc-note">Sending…</div>}
          {error && <div className="nc-note is-error">{error}</div>}
          {launchError && <div className="nc-note is-error">Launch failed: {launchError}</div>}
          {seedNote && <div className="nc-note is-warn">{seedNote}</div>}
          {attachNote && <div className="nc-note">{attachNote}</div>}
        </div>
      </div>

      <AnimatePresence>
        {contextModalOpen && (
          <motion.div
            className="tf-modal-backdrop"
            onClick={() => setContextModalOpen(false)}
            role="dialog"
            aria-modal="true"
            aria-label="Launch context"
            initial={{ opacity: 0 }}
            animate={{ opacity: 1 }}
            exit={{ opacity: 0 }}
            transition={{ duration: 0.16 }}
          >
            <motion.div
              className="tf-modal-sheet nc-context"
              onClick={(e) => e.stopPropagation()}
              initial={{ opacity: 0, transform: "scale(0.97) translateY(6px)" }}
              animate={{ opacity: 1, transform: "scale(1) translateY(0px)" }}
              exit={{ opacity: 0, transform: "scale(0.97) translateY(6px)" }}
              transition={{ duration: 0.16, ease: [0.23, 1, 0.32, 1] }}
            >
              <div className="tf-modal-head">
                <span className="sheet-heading">Launch context</span>
                <button
                  type="button"
                  className="tf-iconbtn"
                  onClick={() => setContextModalOpen(false)}
                  aria-label="Close launch context"
                >
                  <X size={15} />
                </button>
              </div>
              <div className="tf-modal-body">
                <dl className="tf-kv">
                  <dt>Repository</dt>
                  <dd className="code-mono">{repoPath || "Unknown"}</dd>
                  <dt>Branch and commit</dt>
                  <dd className="code-mono">
                    {preflight ? `${preflight.branch} @ ${preflight.headSha}` : "Unknown"}
                  </dd>
                  <dt>Local changes</dt>
                  <dd>
                    {localChanges != null
                      ? `${fmtNum(localChanges)} uncommitted changes stay out of read-only checkouts`
                      : "Unknown"}
                  </dd>
                  <dt>Lead</dt>
                  <dd>
                    {leadParticipant ? `${leadParticipant.label} (${leadParticipant.requestedModel})` : "None"}
                  </dd>
                  <dt>Agents</dt>
                  <dd>
                    {activeParticipants
                      .map((p) => {
                        const scope =
                          p.accessMode === "worktree"
                            ? `worktree ${p.worktreeName}${p.writableScope.trim() ? ` (${p.writableScope.trim()})` : ""}`
                            : "read only";
                        const note = p.assignmentBrief.trim() ? ` · ${p.assignmentBrief.trim().slice(0, 64)}` : "";
                        return `${p.label} [${p.id === orchestrator ? "Lead" : p.role}]: ${scope}${note}`;
                      })
                      .join("; ") || "None"}
                  </dd>
                  <dt>Brief</dt>
                  <dd>{openMode ? "Open brief" : "Strict contract"}</dd>
                  <dt>Tier 1 pass-through</dt>
                  <dd>{enablePassthrough ? "On for this run (127.0.0.1, upstream TLS verified)" : "Off; tiers 2 to 4 capture"}</dd>
                </dl>
                <div className="nc-context-msg">
                  <div className="muted">Message</div>
                  <pre className="code-mono">{objective.trim() || "(empty)"}</pre>
                </div>
                <p className="muted nc-context-foot">Nothing goes to a provider until you send.</p>
              </div>
            </motion.div>
          </motion.div>
        )}
      </AnimatePresence>
    </div>
  );
};
