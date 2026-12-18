export type AtelierGlassPreset = "clear" | "regular" | "smoke";
export type AtelierAppearance = "light" | "dark" | "auto";

export interface AtelierNativeInsets {
  leading: number;
  trailing: number;
  top: number;
}

export interface AtelierGlassState {
  native: boolean;
  preset: AtelierGlassPreset;
  theme: "light" | "dark";
  appearance: AtelierAppearance;
  insets: AtelierNativeInsets | null;
}

export type AtelierGlassAction =
  | { action: "setPreset"; preset: AtelierGlassPreset }
  | { action: "cyclePreset" }
  | { action: "setTheme"; theme: "light" | "dark" }
  | { action: "setAppearance"; appearance: AtelierAppearance }
  | { action: "startWindowDrag" }
  | { action: "getState" };

interface WebKitBridgeHost {
  messageHandlers?: {
    atelierGlass?: {
      postMessage: (payload: AtelierGlassAction) => void;
    };
  };
}

type InjectedState = Partial<Omit<AtelierGlassState, "insets">> & {
  insets?: Partial<AtelierNativeInsets> | null;
};

declare global {
  interface Window {
    __atelierGlass?: InjectedState;
    webkit?: WebKitBridgeHost;
  }
}

const VALID_PRESETS = new Set<AtelierGlassPreset>(["clear", "regular", "smoke"]);
const APPEARANCE_KEY = "tfInsights.appearance";

function normalizePreset(raw?: string | null): AtelierGlassPreset {
  if (raw && VALID_PRESETS.has(raw as AtelierGlassPreset)) {
    return raw as AtelierGlassPreset;
  }
  return "regular";
}

export function normalizeAppearance(raw?: string | null): AtelierAppearance | null {
  return raw === "light" || raw === "dark" || raw === "auto" ? raw : null;
}

function normalizeInsets(raw?: Partial<AtelierNativeInsets> | null): AtelierNativeInsets | null {
  if (!raw || typeof raw !== "object") return null;
  const n = (v: unknown, fallback: number) =>
    typeof v === "number" && Number.isFinite(v) && v >= 0 ? v : fallback;
  return { leading: n(raw.leading, 84), trailing: n(raw.trailing, 132), top: n(raw.top, 52) };
}

/** Theme the operating system asks for right now. */
export function systemTheme(): "light" | "dark" {
  return window.matchMedia?.("(prefers-color-scheme: dark)").matches ? "dark" : "light";
}

export function resolveTheme(appearance: AtelierAppearance): "light" | "dark" {
  return appearance === "auto" ? systemTheme() : appearance;
}

export function readStoredAppearance(): AtelierAppearance | null {
  try {
    return normalizeAppearance(localStorage.getItem(APPEARANCE_KEY));
  } catch {
    return null;
  }
}

export function storeAppearance(appearance: AtelierAppearance): void {
  try {
    localStorage.setItem(APPEARANCE_KEY, appearance);
  } catch {
    // Storage can be unavailable; the choice then lasts for this page only.
  }
}

export function isAtelierGlassRequested(): boolean {
  return Boolean(window.__atelierGlass?.native);
}

export function readInitialAtelierGlassState(): AtelierGlassState {
  const injected = window.__atelierGlass;
  const params = new URLSearchParams(window.location.search);
  const native = Boolean(injected?.native);
  const preset = normalizePreset(injected?.preset ?? params.get("preset"));

  if (native) {
    const theme: "light" | "dark" = injected?.theme === "light" ? "light" : "dark";
    return {
      native,
      preset,
      theme,
      appearance: normalizeAppearance(injected?.appearance) ?? theme,
      insets: normalizeInsets(injected?.insets) ?? { leading: 84, trailing: 132, top: 52 },
    };
  }

  // Browser: ?theme= wins, then the stored choice, then dark.
  const appearance =
    normalizeAppearance(params.get("theme")) ?? readStoredAppearance() ?? "dark";
  return {
    native: false,
    preset,
    theme: resolveTheme(appearance),
    appearance,
    insets: null,
  };
}

export function subscribeAtelierGlassState(
  onChange: (next: AtelierGlassState) => void
): () => void {
  const handler = (evt: Event) => {
    const detail = (evt as CustomEvent<InjectedState>).detail;
    if (!detail || typeof detail !== "object") return;
    const theme: "light" | "dark" = detail.theme === "light" ? "light" : "dark";
    onChange({
      native: Boolean(detail.native ?? window.__atelierGlass?.native),
      preset: normalizePreset(detail.preset),
      theme,
      appearance: normalizeAppearance(detail.appearance) ?? theme,
      insets:
        normalizeInsets(detail.insets ?? window.__atelierGlass?.insets) ??
        { leading: 84, trailing: 132, top: 52 },
    });
  };
  window.addEventListener("atelier-glass-state", handler);
  return () => window.removeEventListener("atelier-glass-state", handler);
}

export function postAtelierGlassAction(payload: AtelierGlassAction): boolean {
  try {
    const handler = window.webkit?.messageHandlers?.atelierGlass;
    if (handler && typeof handler.postMessage === "function") {
      handler.postMessage(payload);
      return true;
    }
  } catch {
    // Running in a web browser without the native shell.
  }
  return false;
}

export function cycleAtelierGlassPreset(current: AtelierGlassPreset): AtelierGlassPreset {
  if (current === "clear") return "regular";
  if (current === "regular") return "smoke";
  return "clear";
}

export function nextAppearance(current: AtelierAppearance): AtelierAppearance {
  if (current === "light") return "dark";
  if (current === "dark") return "auto";
  return "light";
}
