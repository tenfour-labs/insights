import React from "react";
import { AnimatePresence, motion } from "motion/react";
import {
  Ban,
  Bot,
  Bug,
  Check,
  CheckSquare,
  FlaskConical,
  HelpCircle,
  Sparkles,
  Trash2,
  UserCheck,
  X,
} from "lucide-react";
import type { BatchNotePatch } from "../types";
import { fmtNum } from "./Stamps";

interface Props {
  selectedCount: number;
  selectAllMatching: boolean;
  totalMatching: number;
  busy: boolean;
  onApply: (patch: BatchNotePatch, label: string) => void;
  onClearSelection: () => void;
}

export const BatchBar: React.FC<Props> = ({
  selectedCount,
  selectAllMatching,
  totalMatching,
  busy,
  onApply,
  onClearSelection,
}) => {
  const visible = selectedCount > 0 || selectAllMatching;
  const effectiveCount = selectAllMatching ? Math.min(totalMatching, 5000) : selectedCount;
  const countLabel = selectAllMatching
    ? totalMatching > 5000
      ? `Top 5,000 of ${fmtNum(totalMatching)}`
      : `All ${fmtNum(totalMatching)} matching`
    : `${fmtNum(selectedCount)} selected`;

  return (
    <AnimatePresence>
      {visible && (
        <motion.div
          key="tenfour-batch-bar"
          className="batch-bar"
          role="region"
          aria-label="Batch labeling actions"
          initial={{ opacity: 0, transform: "translate(-50%, 24px)" }}
          animate={{ opacity: 1, transform: "translate(-50%, 0px)" }}
          exit={{ opacity: 0, transform: "translate(-50%, 24px)" }}
          transition={{ duration: 0.2, ease: [0.23, 1, 0.32, 1] }}
        >
          <span className="batch-count-pill num">
            <CheckSquare size={14} strokeWidth={2} />
            <span>{busy ? `Applying to ${fmtNum(effectiveCount)}…` : countLabel}</span>
          </span>

          <button
            type="button"
            className="batch-btn"
            disabled={busy}
            onClick={() =>
              onApply(
                { authorOverride: "darrell", merge: true },
                `Marked ${fmtNum(effectiveCount)} as Me`
              )
            }
          >
            <UserCheck size={14} strokeWidth={1.75} />
            <span>Me</span>
          </button>

          <button
            type="button"
            className="batch-btn batch-btn-red"
            disabled={busy}
            onClick={() =>
              onApply(
                { authorOverride: "notDarrell", merge: true },
                `Marked ${fmtNum(effectiveCount)} as Not Me`
              )
            }
          >
            <Bot size={14} strokeWidth={1.75} />
            <span>Not Me</span>
          </button>

          <button
            type="button"
            className="batch-btn"
            disabled={busy}
            onClick={() =>
              onApply(
                { authorOverride: "unsure", merge: true },
                `Marked ${fmtNum(effectiveCount)} as Unsure`
              )
            }
          >
            <HelpCircle size={14} strokeWidth={1.75} />
            <span>Unsure</span>
          </button>

          <button
            type="button"
            className="batch-btn batch-btn-red"
            disabled={busy}
            onClick={() =>
              onApply(
                { ruleBug: true, merge: true },
                `Flagged rule bug on ${fmtNum(effectiveCount)}`
              )
            }
          >
            <Bug size={14} strokeWidth={1.75} />
            <span>Rule Bug</span>
          </button>

          <span className="batch-sep" aria-hidden="true" />

          <button
            type="button"
            className="batch-btn"
            disabled={busy}
            onClick={() =>
              onApply(
                { sftStatus: "include", merge: true },
                `SFT Keep on ${fmtNum(effectiveCount)}`
              )
            }
          >
            <Sparkles size={13.5} strokeWidth={1.7} />
            <Check size={12} />
            <span>SFT</span>
          </button>

          <button
            type="button"
            className="batch-btn"
            disabled={busy}
            onClick={() =>
              onApply(
                { sftStatus: "exclude", merge: true },
                `SFT Drop on ${fmtNum(effectiveCount)}`
              )
            }
          >
            <Sparkles size={13.5} strokeWidth={1.7} />
            <Ban size={12} />
            <span>SFT</span>
          </button>

          <button
            type="button"
            className="batch-btn"
            disabled={busy}
            onClick={() =>
              onApply(
                { evalStatus: "include", merge: true },
                `Eval Keep on ${fmtNum(effectiveCount)}`
              )
            }
          >
            <FlaskConical size={13.5} strokeWidth={1.7} />
            <Check size={12} />
            <span>Eval</span>
          </button>

          <button
            type="button"
            className="batch-btn"
            disabled={busy}
            onClick={() =>
              onApply(
                { evalStatus: "exclude", merge: true },
                `Eval Drop on ${fmtNum(effectiveCount)}`
              )
            }
          >
            <FlaskConical size={13.5} strokeWidth={1.7} />
            <Ban size={12} />
            <span>Eval</span>
          </button>

          <span className="batch-sep" aria-hidden="true" />

          <button
            type="button"
            className="batch-btn batch-btn-ghost"
            disabled={busy}
            onClick={() =>
              onApply({ clear: true }, `Cleared labels on ${fmtNum(effectiveCount)}`)
            }
          >
            <Trash2 size={13.5} strokeWidth={1.7} />
            <span>Clear</span>
          </button>

          <button
            type="button"
            className="batch-btn batch-btn-ghost"
            disabled={busy}
            onClick={onClearSelection}
            aria-label="Clear selection"
          >
            <X size={14} />
          </button>
        </motion.div>
      )}
    </AnimatePresence>
  );
};
