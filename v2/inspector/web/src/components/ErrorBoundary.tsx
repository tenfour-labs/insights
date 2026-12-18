import React, { useEffect, useId, useRef, useState } from "react";
import { Check, Copy, RefreshCw } from "lucide-react";

interface ErrorBoundaryProps {
  /** "view" guards one view inside the app. "app" guards the whole page. */
  scope?: "view" | "app";
  /** The active view. A caught error clears when this changes. */
  resetKey?: string;
  onOpenSkydive?: () => void;
  children: React.ReactNode;
}

interface ErrorBoundaryState {
  error: Error | null;
  resetKey: string | undefined;
}

/**
 * Catches an exception thrown while a view renders, so the sidebar and the other views keep working.
 * The panel shows one line of the error. The full error goes to the browser console.
 */
export class ErrorBoundary extends React.Component<ErrorBoundaryProps, ErrorBoundaryState> {
  state: ErrorBoundaryState = { error: null, resetKey: this.props.resetKey };

  static getDerivedStateFromError(error: unknown): Partial<ErrorBoundaryState> {
    return { error: error instanceof Error ? error : new Error(String(error)) };
  }

  static getDerivedStateFromProps(
    props: ErrorBoundaryProps,
    state: ErrorBoundaryState
  ): Partial<ErrorBoundaryState> | null {
    if (props.resetKey === state.resetKey) return null;
    return { error: null, resetKey: props.resetKey };
  }

  componentDidCatch(error: unknown, info: React.ErrorInfo): void {
    console.error("A view failed to render.", error, info.componentStack);
  }

  private retry = (): void => {
    this.setState({ error: null });
  };

  render(): React.ReactNode {
    const { error } = this.state;
    if (!error) return this.props.children;

    const { scope = "view", onOpenSkydive } = this.props;
    const isApp = scope === "app";
    const firstLine = (error.message || String(error)).split("\n")[0].slice(0, 240);

    return (
      <div className="tf-setup-wrap">
        <section className="tf-setup" role="alert">
          <h2 className="tf-setup-title">
            {isApp ? "TenFour Insights could not be shown" : "This view could not be shown"}
          </h2>
          <p className="tf-setup-text">
            {isApp
              ? "An unexpected error stopped the page."
              : "An unexpected error stopped it. The other views still work."}
          </p>
          <p className="tf-setup-error code-mono">{firstLine}</p>
          <div className="tf-setup-actions">
            {isApp ? (
              <button type="button" className="tf-btn is-primary" onClick={() => window.location.reload()}>
                Reload
              </button>
            ) : (
              <button type="button" className="tf-btn is-primary" onClick={this.retry}>
                Retry view
              </button>
            )}
            {!isApp && onOpenSkydive && (
              <button type="button" className="tf-btn" onClick={onOpenSkydive}>
                Open Skydive
              </button>
            )}
          </div>
        </section>
      </div>
    );
  }
}

const WAREHOUSE_SETUP_STEPS: Array<{ label: string; command: string }> = [
  { label: "Capture your local agent sessions", command: "bash v2/bin/dailyCapture.sh" },
  { label: "Build the warehouse from that capture", command: "cd v2 && .venv/bin/python bin/refreshWarehouse.py" },
];

const CommandRow: React.FC<{ command: string }> = ({ command }) => {
  const [state, setState] = useState<"idle" | "copied" | "failed">("idle");
  const timerRef = useRef<number | null>(null);

  useEffect(
    () => () => {
      if (timerRef.current != null) window.clearTimeout(timerRef.current);
    },
    []
  );

  const copy = async () => {
    let ok = false;
    try {
      await navigator.clipboard.writeText(command);
      ok = true;
    } catch {
      // No clipboard access here. The command text selects in one click, so it can still be copied by hand.
    }
    setState(ok ? "copied" : "failed");
    if (timerRef.current != null) window.clearTimeout(timerRef.current);
    timerRef.current = window.setTimeout(() => setState("idle"), 1600);
  };

  const hint = state === "copied" ? "Copied" : state === "failed" ? "Copy failed. Select the command." : "Copy command";

  return (
    <div className="tf-setup-cmd">
      <code className="code-mono">{command}</code>
      <button type="button" className="tf-iconbtn" onClick={() => void copy()} aria-label={hint} title={hint}>
        {state === "copied" ? <Check size={14} strokeWidth={1.75} /> : <Copy size={14} strokeWidth={1.75} />}
      </button>
      <span className="act-sr" aria-live="polite">
        {state === "idle" ? "" : hint}
      </span>
    </div>
  );
};

interface WarehouseSetupPanelProps {
  /** The view that has nothing to show, as it starts the sentence: "Training", "Analytics". */
  subject: string;
  onRefresh?: () => void;
  refreshing?: boolean;
}

/** Shown on a fresh install, before the local DuckDB warehouse exists. */
export const WarehouseSetupPanel: React.FC<WarehouseSetupPanelProps> = ({ subject, onRefresh, refreshing }) => {
  const titleId = useId();
  return (
    <section className="tf-setup" aria-labelledby={titleId}>
      <h2 className="tf-setup-title" id={titleId}>
        The local warehouse has not been built yet
      </h2>
      <p className="tf-setup-text">
        {subject} reads from a DuckDB warehouse on this machine. Run both commands from the repository root, then click
        Refresh.
      </p>
      <ol className="tf-setup-steps">
        {WAREHOUSE_SETUP_STEPS.map((step, idx) => (
          <li key={step.command}>
            <span className="tf-setup-step">
              {idx + 1}. {step.label}
            </span>
            <CommandRow command={step.command} />
          </li>
        ))}
      </ol>
      <p className="tf-setup-text">
        Step 1 also copies Chrome and Brave history, zsh history, macOS app usage, and VS Code file history. The copies
        stay on this Mac. Add <code>--skip-personal-history</code> to leave them out.
      </p>
      {onRefresh && (
        <div className="tf-setup-actions">
          <button type="button" className="tf-btn" onClick={onRefresh} disabled={refreshing}>
            <RefreshCw size={14} strokeWidth={1.75} aria-hidden="true" />
            Refresh
          </button>
        </div>
      )}
    </section>
  );
};
