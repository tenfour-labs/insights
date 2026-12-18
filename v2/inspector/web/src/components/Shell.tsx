import React, { useEffect, useRef, useState } from "react";
import {
  ArrowUp,
  BarChart3,
  Clock,
  CornerDownRight,
  Database,
  Ellipsis,
  FileText,
  GraduationCap,
  Layers,
  MessageSquare,
  Monitor,
  Moon,
  Radio,
  Search,
  SlidersHorizontal,
  Sun,
  Terminal,
} from "lucide-react";
import { PROVIDER_FAMILIES, familyOfProduct } from "../brandAssets";
import { postAtelierGlassAction, type AtelierAppearance, type AtelierGlassState } from "../glassBridge";
import type { CorpusMeta, ViewMode } from "../types";
import { PRESETS, type PresetDef } from "./ProductDock";
import { fmtNum } from "./Stamps";
import { TenFourMark } from "./TenFourBrand";
import { Tip } from "./Tooltip";

/* ------------------------------------------------------------------ */
/* Launch providers shown as the four mascots                          */
/* ------------------------------------------------------------------ */

export interface ChatProvider {
  /** Launch id used by the teamup API. Antigravity (agy) is the Gemini mascot. */
  id: string;
  name: string;
}

export const CHAT_PROVIDERS: readonly ChatProvider[] = [
  { id: "claude", name: "Claude" },
  { id: "codex", name: "Codex" },
  { id: "agy", name: "Gemini" },
  { id: "hermes", name: "Hermes" },
];

export function chatProviderName(id: string): string {
  return CHAT_PROVIDERS.find((p) => p.id === id)?.name || PROVIDER_FAMILIES[familyOfProduct(id)].name;
}

/** "Message Claude", "Message Claude and Codex", "Message Claude, Codex, and Gemini". */
export function recipientPlaceholder(names: string[]): string {
  if (names.length === 0) return "Message";
  if (names.length === 1) return `Message ${names[0]}`;
  if (names.length === 2) return `Message ${names[0]} and ${names[1]}`;
  return `Message ${names.slice(0, -1).join(", ")}, and ${names[names.length - 1]}`;
}

/* ------------------------------------------------------------------ */
/* Toolbar: mark, global search, appearance                            */
/* ------------------------------------------------------------------ */

interface ToolbarProps {
  glass: AtelierGlassState;
  mode: ViewMode;
  meta: CorpusMeta | null;
  searchQuery: string;
  setSearchQuery: (q: string) => void;
  searchMode: "fts" | "contains";
  toggleSearchMode: () => void;
  searchInputRef: React.RefObject<HTMLInputElement | null>;
  appearance: AtelierAppearance;
  setAppearance: (a: AtelierAppearance) => void;
  filtersOpen: boolean;
  onToggleFilters: () => void;
  activeFilterCount: number;
  triageOpen: boolean;
  onToggleTriage: () => void;
  onOpenHotkeys: () => void;
  onOpenBrandSheet: () => void;
  activePresetId: string | null;
  onApplyPreset: (p: PresetDef) => void;
  showLabels: boolean;
  toggleShowLabels: () => void;
  onCycleGlassPreset: () => void;
  queryMs: number | null;
  onHome: () => void;
}

export const Toolbar: React.FC<ToolbarProps> = ({
  glass,
  mode,
  meta,
  searchQuery,
  setSearchQuery,
  searchMode,
  toggleSearchMode,
  searchInputRef,
  appearance,
  setAppearance,
  filtersOpen,
  onToggleFilters,
  activeFilterCount,
  triageOpen,
  onToggleTriage,
  onOpenHotkeys,
  onOpenBrandSheet,
  activePresetId,
  onApplyPreset,
  showLabels,
  toggleShowLabels,
  onCycleGlassPreset,
  queryMs,
  onHome,
}) => {
  const [menuOpen, setMenuOpen] = useState(false);
  const menuRef = useRef<HTMLDivElement | null>(null);

  useEffect(() => {
    if (!menuOpen) return;
    const onDown = (e: MouseEvent) => {
      if (menuRef.current && !menuRef.current.contains(e.target as Node)) setMenuOpen(false);
    };
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") setMenuOpen(false);
    };
    window.addEventListener("mousedown", onDown);
    window.addEventListener("keydown", onKey);
    return () => {
      window.removeEventListener("mousedown", onDown);
      window.removeEventListener("keydown", onKey);
    };
  }, [menuOpen]);

  const handleMouseDown = (e: React.MouseEvent<HTMLElement>) => {
    if (!glass.native || e.button !== 0) return;
    const target = e.target as HTMLElement | null;
    if (target && target.closest("button, input, select, textarea, a, [role='menu']")) return;
    postAtelierGlassAction({ action: "startWindowDrag" });
  };

  const placeholder = !meta
    ? "Search"
    : mode === "sessions"
    ? `Search ${fmtNum(meta.counts.sessions)} threads`
    : mode === "messages"
    ? `Search ${fmtNum(meta.counts.humanMessages)} prompts`
    : `Search ${fmtNum(meta.counts.events)} events`;

  const overrideTotal = meta?.notesSummary.total || 0;
  const runItem = (fn: () => void) => () => {
    setMenuOpen(false);
    fn();
  };

  return (
    <header
      className={`tf-bar ${glass.native ? "is-native" : ""}`}
      onMouseDown={handleMouseDown}
      style={
        glass.native && glass.insets
          ? ({
              "--inset-leading": `${glass.insets.leading}px`,
              "--inset-trailing": `${glass.insets.trailing}px`,
              ...(glass.insets.top > 0 ? { "--inset-top": `${glass.insets.top}px` } : {}),
            } as React.CSSProperties)
          : undefined
      }
    >
      <button type="button" className="tf-bar-mark" onClick={onHome} aria-label="TenFour Insights" title="TenFour Insights">
        <span className="tf-bar-disc" aria-hidden="true">
          <TenFourMark size={28} animate={false} />
        </span>
        <span className="tf-bar-wordmark">
          <strong>TenFour</strong>
          <span>Insights</span>
        </span>
      </button>

      <div className="tf-search">
        <Search size={14} strokeWidth={1.7} className="tf-search-icon" aria-hidden="true" />
        <input
          ref={searchInputRef}
          type="text"
          className="tf-search-input"
          value={searchQuery}
          onChange={(e) => setSearchQuery(e.target.value)}
          placeholder={placeholder}
          aria-label={placeholder}
          title="Search (⌘F). In Logs, model:, tool:, session:, role:, and kind: narrow the search."
          spellCheck={false}
        />
        {mode === "messages" && (
          <button
            type="button"
            className="tf-search-mode mono"
            onClick={toggleSearchMode}
            title={
              searchMode === "fts"
                ? "Ranked full-text search (BM25). Click for exact substring match."
                : "Exact substring match. Click for ranked full-text search."
            }
          >
            {searchMode === "fts" ? "BM25" : "Exact"}
          </button>
        )}
        <Tip title="Filters" detail="Dates, models, rules, safety flags, and overrides">
          <button
            type="button"
            className={`tf-iconbtn tf-search-btn ${filtersOpen || activeFilterCount > 0 ? "is-on" : ""}`}
            onClick={onToggleFilters}
            aria-label={activeFilterCount > 0 ? `Filters, ${activeFilterCount} active` : "Filters"}
            aria-pressed={filtersOpen}
          >
            <SlidersHorizontal size={14} strokeWidth={1.7} />
            {activeFilterCount > 0 && <span className="tf-count-dot mono">{activeFilterCount}</span>}
          </button>
        </Tip>
        <div className="tf-menu-wrap" ref={menuRef}>
          <button
            type="button"
            className="tf-iconbtn tf-search-btn"
            onClick={() => setMenuOpen((v) => !v)}
            aria-label="Quick views and tools"
            aria-haspopup="menu"
            aria-expanded={menuOpen}
            title="Quick views and tools"
          >
            <Ellipsis size={15} strokeWidth={1.8} />
          </button>
          {menuOpen && (
            <div className="tf-popover tf-menu" role="menu">
              <div className="tf-menu-group" aria-label="Quick views">
                {PRESETS.map((p) => (
                  <button
                    key={p.id}
                    type="button"
                    role="menuitemcheckbox"
                    aria-checked={activePresetId === p.id}
                    className={`tf-menu-item ${activePresetId === p.id ? "is-active" : ""}`}
                    title={p.detail}
                    onClick={runItem(() => onApplyPreset(p))}
                  >
                    <span>{p.label}</span>
                    {p.id === "my-overrides" && overrideTotal > 0 && (
                      <span className="mono tf-menu-key">{fmtNum(overrideTotal)}</span>
                    )}
                  </button>
                ))}
              </div>
              <div className="tf-menu-group">
                <button type="button" role="menuitem" className="tf-menu-item" onClick={runItem(onToggleTriage)}>
                  <span>{triageOpen ? "Exit triage" : "Rapid triage"}</span>
                  <kbd className="mono tf-menu-key">F</kbd>
                </button>
                <a
                  role="menuitem"
                  className="tf-menu-item"
                  href="/api/overrides/export"
                  onClick={() => setMenuOpen(false)}
                >
                  <span>Export overrides and notes</span>
                  <span className="mono tf-menu-key">{fmtNum(overrideTotal)}</span>
                </a>
                <button type="button" role="menuitem" className="tf-menu-item" onClick={runItem(onOpenHotkeys)}>
                  <span>Keyboard shortcuts</span>
                  <kbd className="mono tf-menu-key">?</kbd>
                </button>
                <button
                  type="button"
                  role="menuitemcheckbox"
                  aria-checked={showLabels}
                  className="tf-menu-item"
                  onClick={runItem(toggleShowLabels)}
                >
                  <span>{showLabels ? "Hide button labels" : "Show button labels"}</span>
                  <kbd className="mono tf-menu-key">L</kbd>
                </button>
                <button type="button" role="menuitem" className="tf-menu-item" onClick={runItem(onOpenBrandSheet)}>
                  <span>Brand reference</span>
                </button>
                {glass.native && (
                  <button type="button" role="menuitem" className="tf-menu-item" onClick={runItem(onCycleGlassPreset)}>
                    <span>Titlebar glass: {glass.preset}</span>
                    <kbd className="mono tf-menu-key">G</kbd>
                  </button>
                )}
              </div>
              {meta && (
                <div className="tf-menu-foot mono">
                  {(meta.dbBytes / 1e9).toFixed(2)} GB warehouse
                  {queryMs != null ? ` · last query ${queryMs.toFixed(0)} ms` : ""}
                </div>
              )}
            </div>
          )}
        </div>
      </div>

      {!glass.native && (
        <div className="tf-appearance" role="group" aria-label="Appearance">
          {(
            [
              ["light", "Light", <Sun key="s" size={14} strokeWidth={1.7} />],
              ["dark", "Dark", <Moon key="m" size={14} strokeWidth={1.7} />],
              ["auto", "Auto", <Monitor key="a" size={14} strokeWidth={1.7} />],
            ] as Array<[AtelierAppearance, string, React.ReactNode]>
          ).map(([id, label, icon]) => (
            <button
              key={id}
              type="button"
              data-appearance={id}
              aria-pressed={appearance === id}
              aria-label={`${label} appearance`}
              title={`${label} appearance (T switches light and dark)`}
              onClick={() => setAppearance(id)}
            >
              {icon}
            </button>
          ))}
        </div>
      )}
    </header>
  );
};

/* ------------------------------------------------------------------ */
/* Sidebar: eight names in groups of 2, 3, 2, and 1                     */
/* ------------------------------------------------------------------ */

interface SidebarProps {
  mode: ViewMode;
  setMode: (m: ViewMode) => void;
  meta: CorpusMeta | null;
  liveSessionsCount?: number | null;
  teamupsCount: number | null;
  skydiveActive?: boolean | null;
  activeSessionLabel: string | null;
  watchdogAlert: boolean | null;
  integrityHealthy: boolean | null;
}

interface NavItem {
  id: ViewMode;
  label: string;
  detail: string;
  meta?: string;
  icon: React.ReactNode;
  dot?: "crimson" | "brass" | "jade";
  isSub?: boolean;
}

interface NavGroup {
  heading: string;
  items: NavItem[];
}

export const Sidebar: React.FC<SidebarProps> = ({
  mode,
  setMode,
  meta,
  liveSessionsCount,
  teamupsCount,
  skydiveActive,
  activeSessionLabel,
  watchdogAlert,
  integrityHealthy,
}) => {
  const ic = { size: 15, strokeWidth: 1.6 };
  const subIc = { size: 13, strokeWidth: 1.6 };
  const groups: NavGroup[] = [
    {
      heading: "Workspace",
      items: [
        {
          id: "newTeamup",
          label: "New Chat",
          detail: "Message one agent or launch a multi-agent Teamup",
          meta: "Shortcut 0",
          icon: <MessageSquare {...ic} />,
        },
        {
          id: "skydive",
          label: "Skydive",
          detail: "Control Skydive sessions, Hands-Off per-app locks, review timeline, and 7-day backups",
          meta: skydiveActive ? "Active on this Mac" : "Local Skydive control & monitor",
          icon: <Monitor {...ic} />,
          dot: skydiveActive ? "jade" : undefined,
        },
        {
          id: "teamups",
          label: "Teamups",
          detail: "Coordinated multi-agent runs, shared boards, and verified findings",
          meta: `Shortcut 4${teamupsCount != null ? ` · ${fmtNum(teamupsCount)} teamups` : ""}`,
          icon: <Layers {...ic} />,
        },
        {
          id: "live",
          label: "Live",
          detail: "Watch active Claude, Codex, Gemini, and terminal sessions in real time",
          meta: `Shortcut 9${liveSessionsCount != null ? ` · ${fmtNum(liveSessionsCount)} active` : ""}`,
          icon: <Radio {...ic} />,
          dot: liveSessionsCount && liveSessionsCount > 0 ? "jade" : undefined,
        },
      ],
    },
    {
      heading: "Archive",
      items: [
        {
          id: "sessions",
          label: "History",
          detail: "Past conversations across every model and host",
          meta: `Shortcut 1${meta ? ` · ${fmtNum(meta.counts.sessions)} threads` : ""}`,
          icon: <Clock {...ic} />,
        },
        ...(activeSessionLabel
          ? [
              {
                id: "reconstruct" as ViewMode,
                label: "Thread",
                detail: `Open conversation turn by turn: ${activeSessionLabel}`,
                meta: "Shortcut 6 · under History",
                icon: <CornerDownRight {...subIc} />,
                isSub: true,
              },
            ]
          : []),
        {
          id: "messages",
          label: "Prompts",
          detail: "Prompts you wrote or dictated across all sessions",
          meta: `Shortcut 2${meta ? ` · ${fmtNum(meta.counts.humanMessages)} prompts` : ""}`,
          icon: <FileText {...ic} />,
        },
        {
          id: "events",
          label: "Logs",
          detail: "Raw event stream: prompts, replies, reasoning, tool calls, tool results, system, and meta",
          meta: `Shortcut 3${meta ? ` · ${fmtNum(meta.counts.events)} events` : ""}`,
          icon: <Terminal {...ic} />,
        },
      ],
    },
    {
      heading: "Lab",
      items: [
        {
          id: "observability",
          label: "Analytics",
          detail:
            watchdogAlert === true
              ? "7, 14, and 30-day focus, spend, waiting time, and Codex summary coverage. An alert is active."
              : "7, 14, and 30-day focus, spend, waiting time, and Codex summary coverage",
          meta: "Shortcut 7",
          icon: <BarChart3 {...ic} />,
          dot: watchdogAlert === true ? "crimson" : undefined,
        },
        {
          id: "studio",
          label: "Training",
          detail: "Curate episodes, replay decisions, manage model versions, recipes, and Cloud RLVR",
          meta: "Shortcut 8",
          icon: <GraduationCap {...ic} />,
        },
      ],
    },
  ];
  const backups: NavItem = {
    id: "vault",
    label: "Backups",
    detail:
      integrityHealthy === false
        ? "Backup coverage, restore tests, and capture rules. Attention needed."
        : "Backup coverage, restore tests, and capture rules",
    meta: "Shortcut 5",
    icon: <Database {...ic} />,
    dot: integrityHealthy === false ? "brass" : undefined,
  };

  const renderItem = (item: NavItem) => {
    const active = mode === item.id;
    return (
      <Tip key={item.id} title={item.label} detail={item.detail} meta={item.meta}>
        <button
          type="button"
          data-mode={item.id}
          className={`tf-nav-item ${item.isSub ? "is-sub" : ""} ${active ? "is-active" : ""}`}
          onClick={() => setMode(item.id)}
          aria-current={active ? "page" : undefined}
          aria-label={item.label}
        >
          {item.icon}
          <span className="tf-nav-label">{item.label}</span>
          {item.dot && <span className={`tf-dot is-${item.dot}`} aria-hidden="true" />}
        </button>
      </Tip>
    );
  };

  return (
    <nav className="tf-side" aria-label="Views">
      <div className="tf-nav-groups">
        {groups.map((g) => (
          <div className="tf-nav-group" key={g.heading}>
            <div className="tf-nav-group-label" aria-hidden="true">
              {g.heading}
            </div>
            {g.items.map(renderItem)}
          </div>
        ))}
      </div>
      <div className="tf-nav-group">{renderItem(backups)}</div>
    </nav>
  );
};

/* ------------------------------------------------------------------ */
/* Bottom message dock                                                  */
/* ------------------------------------------------------------------ */

interface QuickDockProps {
  inputRef: React.RefObject<HTMLInputElement | null>;
  onSubmit: (text: string, recipients: string[]) => void;
}

/**
 * 56px message field on every view except New Chat. The four mascots pick the recipients;
 * the first lit one leads. Sending hands the message to New Chat, which launches the run.
 */
export const QuickDock: React.FC<QuickDockProps> = ({ inputRef, onSubmit }) => {
  const [recipients, setRecipients] = useState<string[]>(["claude"]);
  const [text, setText] = useState("");

  const toggle = (id: string) => {
    setRecipients((prev) => {
      if (id === "hermes") return ["hermes"];
      if (prev.includes("hermes")) return [id];
      if (prev.includes(id)) {
        const next = prev.filter((x) => x !== id);
        return next.length > 0 ? next : prev;
      }
      return CHAT_PROVIDERS.map((p) => p.id).filter((x) => prev.includes(x) || x === id);
    });
  };

  const names = recipients.map(chatProviderName);
  const placeholder = recipientPlaceholder(names);
  const submit = () => {
    const t = text.trim();
    if (!t) return;
    onSubmit(t, recipients);
    setText("");
  };

  return (
    <footer className="tf-dock" aria-label="Quick message">
      <div className="tf-dock-mascots" role="group" aria-label="Recipients">
        {CHAT_PROVIDERS.map((p) => {
          const on = recipients.includes(p.id);
          const src = PROVIDER_FAMILIES[familyOfProduct(p.id)].mascotSrc || "";
          return (
            <button
              key={p.id}
              type="button"
              className={`tf-dock-mascot ${on ? "is-on" : ""}`}
              aria-pressed={on}
              aria-label={p.name}
              title={on ? `${p.name} receives the message` : `Add ${p.name}`}
              onClick={() => toggle(p.id)}
            >
              <img src={src} alt="" width={28} height={28} draggable={false} />
            </button>
          );
        })}
      </div>
      <input
        ref={inputRef}
        type="text"
        className="tf-dock-input"
        value={text}
        onChange={(e) => setText(e.target.value)}
        onKeyDown={(e) => {
          if (e.key === "Enter" && !e.nativeEvent.isComposing) {
            e.preventDefault();
            submit();
          }
        }}
        placeholder={placeholder}
        aria-label={placeholder}
        title="New message (⌘N). Return sends it and opens the run."
      />
      <button type="button" className="tf-send" onClick={submit} disabled={!text.trim()} aria-label="Send">
        <ArrowUp size={16} strokeWidth={2} />
      </button>
    </footer>
  );
};
