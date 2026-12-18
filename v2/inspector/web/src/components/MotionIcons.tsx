import React from "react";
import {
  Bot,
  Boxes,
  Bug,
  CheckCircle2,
  Copy,
  FlaskConical,
  GitBranch,
  HelpCircle,
  KeyRound,
  Mic,
  PenLine,
  Play,
  Scissors,
  ShieldAlert,
  Sparkles,
  Tag,
  UserCheck,
} from "lucide-react";
import { getProductBrand, ICONS, IconKey } from "../brandAssets";
import { Tip } from "./Tooltip";

/**
 * Clean Obsidian-style Lucide line-art icon renderer for all non-mascot symbols.
 * Stroke weight stays crisp (1.65px) and inherits current card/theme ink cleanly.
 */
export const LucideIconGlyph: React.FC<{ icon: IconKey; size?: number; strokeWidth?: number }> = ({
  icon,
  size = 14.5,
  strokeWidth = 1.65,
}) => {
  switch (icon) {
    case "authorMe":
      return <UserCheck size={size} strokeWidth={strokeWidth} />;
    case "authorNotMe":
      return <Bot size={size} strokeWidth={strokeWidth} />;
    case "authorUnsure":
      return <HelpCircle size={size} strokeWidth={strokeWidth} />;
    case "canonical":
      return <CheckCircle2 size={size} strokeWidth={strokeWidth} />;
    case "duplicate":
      return <Copy size={size} strokeWidth={strokeWidth} />;
    case "ruleBug":
      return <Bug size={size} strokeWidth={strokeWidth} />;
    case "diffShears":
      return <Scissors size={size} strokeWidth={strokeWidth} />;
    case "voiceWave":
      return <Mic size={size} strokeWidth={strokeWidth} />;
    case "secretKey":
      return <KeyRound size={size} strokeWidth={strokeWidth} />;
    case "piiShield":
      return <ShieldAlert size={size} strokeWidth={strokeWidth} />;
    case "benchmarkFlask":
      return <FlaskConical size={size} strokeWidth={strokeWidth} />;
    case "treeBranch":
      return <GitBranch size={size} strokeWidth={strokeWidth} />;
    case "externalTag":
      return <Tag size={size} strokeWidth={strokeWidth} />;
    case "sftSpark":
      return <Sparkles size={size} strokeWidth={strokeWidth} />;
    case "noteBrush":
      return <PenLine size={size} strokeWidth={strokeWidth} />;
    case "replayReel":
      return <Play size={size} strokeWidth={strokeWidth} />;
  }
};

/**
 * Product Identity Icon:
 * Renders Darrell's 4 custom mascot stickers for Codex, Claude, Hermes, Gemini,
 * and a crisp Lucide Boxes line-art glyph for "Other" sources.
 * Text label stays hidden by default and reveals smoothly on hover (or Labels toggle).
 */
export const ProductMascot: React.FC<{
  product: string;
  snapshot?: string;
  host?: string;
  client?: string;
  size?: number;
  showLabels?: boolean;
  interactive?: boolean;
  active?: boolean;
  onClick?: (e: React.MouseEvent) => void;
}> = ({
  product,
  snapshot,
  host,
  client,
  size = 36,
  showLabels = false,
  interactive = false,
  active = false,
  onClick,
}) => {
  const brand = getProductBrand(product);
  const detailParts = [
    brand.note || "",
    snapshot ? `Snapshot ${snapshot}` : "",
    host ? `Host ${host}` : "",
    client ? `Client ${client}` : "",
  ].filter(Boolean);

  const inner = (
    <span
      className={`tf-mascot-pill ${showLabels ? "labels-on" : ""} ${
        interactive ? "is-interactive" : ""
      } ${active ? "is-active" : ""}`}
      style={
        {
          "--item-rgb": brand.accentRgb,
          "--item-hex": brand.accentHex,
        } as React.CSSProperties
      }
      onClick={onClick}
    >
      {brand.mascotSrc ? (
        <img
          src={brand.mascotSrc}
          alt={brand.label}
          width={size}
          height={size}
          className="tf-mascot-img"
          draggable={false}
        />
      ) : (
        <span
          className="tf-other-glyph"
          style={{ width: size, height: size }}
          aria-hidden="true"
        >
          <Boxes size={Math.max(15, Math.round(size * 0.62))} strokeWidth={1.65} />
        </span>
      )}
      <span className="tf-hover-label">
        <span className="tf-hover-label-inner">{brand.label}</span>
      </span>
    </span>
  );

  return (
    <Tip
      title={brand.label}
      detail={detailParts.length ? detailParts.join(" · ") : undefined}
      meta={product}
      accentRgb={brand.accentRgb}
    >
      {inner}
    </Tip>
  );
};

/**
 * Obsidian-style crisp Lucide line-art badge.
 * Pure icon at rest; smooth hover-animated label unfurl.
 */
export const AtelierIcon: React.FC<{
  icon: IconKey;
  title: string;
  detail?: string;
  meta?: string;
  size?: number;
  count?: number | string;
  active?: boolean;
  overrideRing?: boolean;
  showLabel?: boolean;
  label?: string;
  onClick?: (e: React.MouseEvent) => void;
}> = ({
  icon,
  title,
  detail,
  meta,
  size = 16.5,
  count,
  active = false,
  overrideRing = false,
  showLabel = false,
  label,
  onClick,
}) => {
  const asset = ICONS[icon];
  const displayLabel = label || asset.label;
  const Tag = onClick ? "button" : "span";
  const glyphSize = size > 19 ? 16.5 : size;

  const node = (
    <Tag
      type={onClick ? "button" : undefined}
      className={`tf-atelier-icon ${active ? "is-active" : ""} ${
        overrideRing ? "has-override-ring" : ""
      } ${showLabel ? "labels-on" : ""} ${onClick ? "is-btn" : ""}`}
      style={
        {
          "--item-rgb": asset.accentRgb,
          "--item-hex": asset.accentHex,
        } as React.CSSProperties
      }
      onClick={onClick}
      aria-label={title}
      tabIndex={onClick ? undefined : 0}
    >
      <span className="tf-atelier-glyph" aria-hidden="true">
        <LucideIconGlyph icon={icon} size={glyphSize} strokeWidth={1.65} />
      </span>
      {count !== undefined && <span className="tf-atelier-count num">{count}</span>}
      <span className="tf-hover-label">
        <span className="tf-hover-label-inner">{displayLabel}</span>
      </span>
    </Tag>
  );

  return (
    <Tip title={title} detail={detail} meta={meta} accentRgb={asset.accentRgb}>
      {node}
    </Tip>
  );
};
