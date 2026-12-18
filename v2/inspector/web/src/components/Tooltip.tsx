import React, { useCallback, useEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";

/**
 * Emil-style instant-reopen tooltip system with dynamic icon accent bar.
 * - Automatically places right-of-trigger for left-dock icons (zero left-edge clipping)
 * - Gated to fine hover pointers so mobile taps never stick tooltips on screen
 * - 140ms initial warm-up, 0ms instant switching across adjacent icons
 */

let lastCloseTs = 0;
const WARM_WINDOW_MS = 450;

interface TipState {
  title: string;
  detail?: string;
  meta?: string;
  accentRgb?: string;
  x: number;
  y: number;
  placement: "top" | "bottom" | "right";
  instant: boolean;
}

type Listener = (s: TipState | null) => void;
const listeners = new Set<Listener>();
let currentTip: TipState | null = null;

function broadcast(next: TipState | null) {
  currentTip = next;
  listeners.forEach((fn) => fn(next));
}

export const TooltipHost: React.FC = () => {
  const [tip, setTip] = useState<TipState | null>(currentTip);

  useEffect(() => {
    listeners.add(setTip);
    const hide = () => broadcast(null);
    window.addEventListener("scroll", hide, true);
    window.addEventListener("resize", hide);
    return () => {
      listeners.delete(setTip);
      window.removeEventListener("scroll", hide, true);
      window.removeEventListener("resize", hide);
    };
  }, []);

  if (!tip) return null;

  return createPortal(
    <div
      className={`tf-tooltip is-${tip.placement} ${tip.instant ? "is-instant" : ""}`}
      style={{ left: tip.x, top: tip.y }}
      role="tooltip"
    >
      <div className="tf-tooltip-title">{tip.title}</div>
      {tip.detail && <div className="tf-tooltip-detail">{tip.detail}</div>}
      {tip.meta && <div className="tf-tooltip-meta code-mono">{tip.meta}</div>}
    </div>,
    document.body
  );
};

interface TipProps {
  title: string;
  detail?: string;
  meta?: string;
  accentRgb?: string;
  children: React.ReactElement;
}

export const Tip: React.FC<TipProps> = ({ title, detail, meta, accentRgb, children }) => {
  const timerRef = useRef<number | null>(null);

  const clearTimer = () => {
    if (timerRef.current !== null) {
      window.clearTimeout(timerRef.current);
      timerRef.current = null;
    }
  };

  const showFromEl = useCallback(
    (el: HTMLElement, instant: boolean) => {
      const r = el.getBoundingClientRect();
      // Left vertical dock items open cleanly to the right so they never clip the left edge
      if (r.left < 96 && window.innerWidth > 960) {
        const y = Math.max(48, Math.min(window.innerHeight - 56, r.top + r.height / 2));
        broadcast({ title, detail, meta, accentRgb, x: r.right + 12, y, placement: "right", instant });
        return;
      }
      const placement: "top" | "bottom" = r.top < 92 ? "bottom" : "top";
      const centerX = Math.max(160, Math.min(window.innerWidth - 160, r.left + r.width / 2));
      const y = placement === "top" ? r.top - 10 : r.bottom + 10;
      broadcast({ title, detail, meta, accentRgb, x: centerX, y, placement, instant });
    },
    [title, detail, meta, accentRgb]
  );

  const canHover = () =>
    typeof window !== "undefined" &&
    window.innerWidth > 960 &&
    window.matchMedia("(hover: hover) and (pointer: fine)").matches;

  const onEnter = (e: React.MouseEvent<HTMLElement> | React.FocusEvent<HTMLElement>) => {
    if (!canHover()) return;
    clearTimer();
    const isWarm = currentTip !== null || Date.now() - lastCloseTs < WARM_WINDOW_MS;
    if (isWarm) {
      showFromEl(e.currentTarget, true);
    } else {
      const target = e.currentTarget;
      timerRef.current = window.setTimeout(() => {
        showFromEl(target, false);
      }, 140);
    }
  };

  const onLeave = () => {
    clearTimer();
    if (currentTip) {
      lastCloseTs = Date.now();
      broadcast(null);
    }
  };

  useEffect(() => () => clearTimer(), []);

  return React.cloneElement(children as React.ReactElement<Record<string, unknown>>, {
    // Strip any native HTML title attribute on the wrapped trigger so the OS never spawns an overlapping second tooltip.
    title: undefined,
    onMouseEnter: (e: React.MouseEvent<HTMLElement>) => {
      (children.props as Record<string, ((ev: unknown) => void) | undefined>).onMouseEnter?.(e);
      onEnter(e);
    },
    onMouseLeave: (e: React.MouseEvent<HTMLElement>) => {
      (children.props as Record<string, ((ev: unknown) => void) | undefined>).onMouseLeave?.(e);
      onLeave();
    },
    onFocus: (e: React.FocusEvent<HTMLElement>) => {
      (children.props as Record<string, ((ev: unknown) => void) | undefined>).onFocus?.(e);
      onEnter(e);
    },
    onBlur: (e: React.FocusEvent<HTMLElement>) => {
      (children.props as Record<string, ((ev: unknown) => void) | undefined>).onBlur?.(e);
      onLeave();
    },
  });
};
