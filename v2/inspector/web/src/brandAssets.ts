/**
 * Provider registry: the four mascots (Claude, Codex, Gemini, Hermes) and a grey Other group.
 * Locked colours: Claude #DA7756, Codex #8E9EFB, Gemini #8DFFD9, Hermes #FFFFFF
 * (#D4D4D8 where white has no ground to sit on), Other #6C727D.
 * Provider colour draws on the black chart stage, on mascot discs, and on 8x16 chips only.
 */

export type ProductFamily = "codex" | "claude" | "hermes" | "gemini" | "other";

export interface ProductBrand {
  id: string;
  family: ProductFamily;
  cardClass: `card-${ProductFamily}`;
  label: string;
  mascotSrc: string | null; // null => clean Lucide Boxes line-art icon
  accentHex: string;
  accentRgb: string;
  swatchNote?: string;
  note?: string;
}

export interface TelemetryIconMeta {
  label: string;
  accentHex: string;
  accentRgb: string;
}

const CODEX_BRAND: ProductBrand = {
  id: "codex",
  family: "codex",
  cardClass: "card-codex",
  label: "Codex / ChatGPT",
  mascotSrc: "/brand/mascots/codex.png",
  accentHex: "#8E9EFB",
  accentRgb: "142, 158, 251",
  swatchNote: "#8E9EFB · Black ink",
};

const CLAUDE_BRAND: ProductBrand = {
  id: "claude",
  family: "claude",
  cardClass: "card-claude",
  label: "Claude",
  mascotSrc: "/brand/mascots/claude.png",
  accentHex: "#DA7756",
  accentRgb: "218, 119, 86",
  swatchNote: "#DA7756 · Black ink",
};

const HERMES_BRAND: ProductBrand = {
  id: "hermes",
  family: "hermes",
  cardClass: "card-hermes",
  label: "Hermes",
  mascotSrc: "/brand/mascots/hermes.png",
  accentHex: "#FFFFFF",
  accentRgb: "255, 255, 255",
  swatchNote: "#FFFFFF on black · #D4D4D8 muted",
};

const GEMINI_BRAND: ProductBrand = {
  id: "gemini",
  family: "gemini",
  cardClass: "card-gemini",
  label: "Gemini / Antigravity",
  mascotSrc: "/brand/mascots/gemini.png",
  accentHex: "#8DFFD9",
  accentRgb: "141, 255, 217",
  swatchNote: "#8DFFD9 · Black ink",
};

const OTHER_BRAND: ProductBrand = {
  id: "other",
  family: "other",
  cardClass: "card-other",
  label: "Other",
  mascotSrc: null,
  accentHex: "#6C727D",
  accentRgb: "108, 114, 125",
  swatchNote: "#6C727D · Neutral grey",
  note: "Cursor, dsh harness, OpenCode, Grok CLI, Copilot, and archived sources",
};

export function getProductBrand(product: string): ProductBrand {
  const p = (product || "").toLowerCase();
  if (p === "chatgpt" || p === "openai") {
    return { ...CODEX_BRAND, id: product || "codex", label: p === "openai" ? "OpenAI / Codex" : "ChatGPT" };
  }
  if (p === "skydive" || p.startsWith("skydive")) {
    return {
      ...CODEX_BRAND,
      id: product || "skydive",
      label: "Skydive",
      mascotSrc: "/brand/mascots/skydive.png",
    };
  }
  if (p === "skysight") {
    return {
      ...CODEX_BRAND,
      id: product || "skysight",
      label: "Skysight",
      mascotSrc: "/brand/mascots/skydive.png",
    };
  }
  if (p.startsWith("codex")) {
    return {
      ...CODEX_BRAND,
      id: product,
      label: product === "codex" ? "Codex" : `Codex (${product.replace("codex", "")})`,
    };
  }
  if (p === "claudeai" || p === "claudeweb") {
    return { ...CLAUDE_BRAND, id: product, label: "Claude Web" };
  }
  if (p === "cowork") {
    return { ...CLAUDE_BRAND, id: product, label: "Cowork" };
  }
  if (p.startsWith("claude") || p === "anthropic") {
    return {
      ...CLAUDE_BRAND,
      id: product,
      label: product === "claudeCode" ? "Claude Code" : p === "anthropic" ? "Anthropic / Claude" : product,
    };
  }
  if (p === "hermes" || p === "openclaw") {
    return { ...HERMES_BRAND, id: product, label: product === "hermes" ? "Hermes" : "OpenClaw" };
  }
  if (p.includes("gemini") || p.includes("antigravity") || p === "agy" || p === "google") {
    return {
      ...GEMINI_BRAND,
      id: product,
      label:
        product === "geminiCli"
          ? "Gemini CLI"
          : p.includes("antigravity") || p === "agy"
          ? "Antigravity"
          : p === "google"
          ? "Google / Gemini"
          : "Gemini",
    };
  }
  return {
    ...OTHER_BRAND,
    id: product || "other",
    label: product === "dsh" ? "dsh (Harness)" : product === "cursor" ? "Cursor" : product || "Other",
  };
}

/** The four mascot providers in their fixed order, then Other. */
export const PROVIDER_ORDER: readonly ProductFamily[] = ["claude", "codex", "gemini", "hermes", "other"];

export interface ProviderFamilyInfo {
  family: ProductFamily;
  name: string;
  mascotSrc: string | null;
  colorVar: string;
  colorHex: string;
}

export const PROVIDER_FAMILIES: Record<ProductFamily, ProviderFamilyInfo> = {
  claude: { family: "claude", name: "Claude", mascotSrc: CLAUDE_BRAND.mascotSrc, colorVar: "var(--claude)", colorHex: "#DA7756" },
  codex: { family: "codex", name: "Codex", mascotSrc: CODEX_BRAND.mascotSrc, colorVar: "var(--codex)", colorHex: "#8E9EFB" },
  gemini: { family: "gemini", name: "Gemini", mascotSrc: GEMINI_BRAND.mascotSrc, colorVar: "var(--gemini)", colorHex: "#8DFFD9" },
  hermes: { family: "hermes", name: "Hermes", mascotSrc: HERMES_BRAND.mascotSrc, colorVar: "var(--hermes)", colorHex: "#FFFFFF" },
  other: { family: "other", name: "Other", mascotSrc: null, colorVar: "var(--other)", colorHex: "#6C727D" },
};

/** Provider family of a warehouse product or a launch provider id (agy is Gemini). */
export function familyOfProduct(product: string): ProductFamily {
  return getProductBrand(product).family;
}

/**
 * Short model tag for one-line rows and captions: drops the vendor prefix and the date suffix.
 * claude-fable-5-2 -> fable-5-2, gemini-4-neon-xhigh -> neon-xhigh, gpt-6.3-astra stays.
 */
export function shortModelTag(model: string): string {
  let m = (model || "").trim();
  if (!m) return "";
  const slash = m.lastIndexOf("/");
  if (slash >= 0) m = m.slice(slash + 1);
  m = m.replace(/^claude-/i, "").replace(/^gemini-\d+(?:\.\d+)?-/i, "").replace(/^models\//i, "");
  m = m.replace(/-20\d{6}$/, "").replace(/@20\d{6}$/, "");
  return m;
}

/** The five filter groups: four mascot providers and Other. */
export const DOCK_PRODUCTS = [
  {
    key: "codex",
    products: ["codex", "chatgpt", "codexHistory", "codexExtras", "codexDictation"],
    brand: { ...CODEX_BRAND, label: "Codex & ChatGPT" },
  },
  {
    key: "claude",
    products: ["claudeCode", "claudeCodeCloud", "claudeCodeHistory", "claudeAi", "claudeDesign", "cowork"],
    brand: { ...CLAUDE_BRAND, label: "Claude" },
  },
  {
    key: "hermes",
    products: ["hermes", "openclaw"],
    brand: HERMES_BRAND,
  },
  {
    key: "gemini",
    products: ["antigravity", "geminiCli"],
    brand: GEMINI_BRAND,
  },
  {
    key: "other",
    products: [
      "cursor",
      "dsh",
      "gymLedger",
      "opencode",
      "grokCli",
      "augustDb",
      "tokenDashboard",
      "savedTranscript",
      "copilot",
      "vmlx",
    ],
    brand: OTHER_BRAND,
  },
] as const;

export const ICONS = {
  authorMe: {
    label: "Me (Owner)",
    accentHex: "#3E8E75",
    accentRgb: "62, 142, 117",
  },
  authorNotMe: {
    label: "Not Me (Agent)",
    accentHex: "#CF1041",
    accentRgb: "207, 16, 65",
  },
  authorUnsure: {
    label: "Unsure",
    accentHex: "#D49653",
    accentRgb: "212, 150, 83",
  },
  canonical: {
    label: "Canonical",
    accentHex: "#3E8E75",
    accentRgb: "62, 142, 117",
  },
  duplicate: {
    label: "Duplicate Copy",
    accentHex: "#6C727D",
    accentRgb: "108, 114, 125",
  },
  ruleBug: {
    label: "Rule Bug",
    accentHex: "#CF1041",
    accentRgb: "207, 16, 65",
  },
  diffShears: {
    label: "Removed Spans Diff",
    accentHex: "#D49653",
    accentRgb: "212, 150, 83",
  },
  voiceWave: {
    label: "Voice / Dictation",
    accentHex: "#7467A3",
    accentRgb: "116, 103, 163",
  },
  secretKey: {
    label: "Secret Flagged",
    accentHex: "#CF1041",
    accentRgb: "207, 16, 65",
  },
  piiShield: {
    label: "PII Flagged",
    accentHex: "#CF1041",
    accentRgb: "207, 16, 65",
  },
  benchmarkFlask: {
    label: "BenchmarkV1",
    accentHex: "#2D8A7B",
    accentRgb: "45, 138, 123",
  },
  treeBranch: {
    label: "Subagent / Branch",
    accentHex: "#C9823A",
    accentRgb: "201, 130, 58",
  },
  externalTag: {
    label: "External Labels",
    accentHex: "#D49653",
    accentRgb: "212, 150, 83",
  },
  sftSpark: {
    label: "SFT Curation",
    accentHex: "#3E8E75",
    accentRgb: "62, 142, 117",
  },
  noteBrush: {
    label: "Review Note",
    accentHex: "#CF1041",
    accentRgb: "207, 16, 65",
  },
  replayReel: {
    label: "Session Reel",
    accentHex: "#1F2229",
    accentRgb: "31, 34, 41",
  },
} satisfies Record<string, TelemetryIconMeta>;

export type IconKey = keyof typeof ICONS;
