import React, { useEffect } from "react";
import { AnimatePresence, motion } from "motion/react";
import { Keyboard, X } from "lucide-react";

export const HotkeyModal: React.FC<{ open: boolean; onClose: () => void }> = ({ open, onClose }) => {
  useEffect(() => {
    if (!open) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") onClose();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [open, onClose]);

  return (
    <AnimatePresence>
      {open && (
        <motion.div
          className="tf-modal-backdrop"
          onClick={onClose}
          role="dialog"
          aria-modal="true"
          aria-label="Keyboard shortcuts"
          initial={{ opacity: 0 }}
          animate={{ opacity: 1 }}
          exit={{ opacity: 0 }}
          transition={{ duration: 0.16 }}
        >
          <motion.div
            className="tf-modal-sheet"
            style={{ width: "min(820px, 100%)" }}
            onClick={(e) => e.stopPropagation()}
            initial={{ opacity: 0, transform: "scale(0.96) translateY(8px)" }}
            animate={{ opacity: 1, transform: "scale(1) translateY(0px)" }}
            exit={{ opacity: 0, transform: "scale(0.96) translateY(8px)" }}
            transition={{ duration: 0.18, ease: [0.23, 1, 0.32, 1] }}
          >
            <div className="tf-modal-head">
              <div style={{ display: "flex", alignItems: "center", gap: 10 }}>
                <Keyboard size={17} strokeWidth={1.75} style={{ color: "var(--tf-red)" }} />
                <span className="sheet-heading">Keyboard Shortcuts &amp; Rapid Labeling</span>
              </div>
              <button type="button" className="tf-icon-btn sm" onClick={onClose} aria-label="Close">
                <X size={15} />
              </button>
            </div>

            <div className="tf-modal-body">
              <div className="hotkey-grid">
                <div className="hotkey-col">
                  <div className="hotkey-col-title">Navigation</div>
                  <div className="hotkey-row">
                    <span>Next / previous item</span>
                    <span className="hotkey-keys">
                      <kbd className="tf-kbd">J</kbd>
                      <kbd className="tf-kbd">K</kbd>
                    </span>
                  </div>
                  <div className="hotkey-row">
                    <span>Enter / exit Rapid Triage</span>
                    <span className="hotkey-keys">
                      <kbd className="tf-kbd">F</kbd>
                    </span>
                  </div>
                  <div className="hotkey-row">
                    <span>History / Prompts / Logs</span>
                    <span className="hotkey-keys">
                      <kbd className="tf-kbd">1</kbd>
                      <kbd className="tf-kbd">2</kbd>
                      <kbd className="tf-kbd">3</kbd>
                    </span>
                  </div>
                  <div className="hotkey-row">
                    <span>New Chat / Teamups / Backups</span>
                    <span className="hotkey-keys">
                      <kbd className="tf-kbd">0</kbd>
                      <kbd className="tf-kbd">4</kbd>
                      <kbd className="tf-kbd">5</kbd>
                    </span>
                  </div>
                  <div className="hotkey-row">
                    <span>Analytics / Training / Live</span>
                    <span className="hotkey-keys">
                      <kbd className="tf-kbd">7</kbd>
                      <kbd className="tf-kbd">8</kbd>
                      <kbd className="tf-kbd">9</kbd>
                    </span>
                  </div>
                  <div className="hotkey-row">
                    <span>Open Details / Open Thread</span>
                    <span className="hotkey-keys">
                      <kbd className="tf-kbd">O</kbd>
                      <kbd className="tf-kbd">R</kbd>
                    </span>
                  </div>
                  <div className="hotkey-row">
                    <span>Focus search / Light-Dark / Labels</span>
                    <span className="hotkey-keys">
                      <kbd className="tf-kbd">/</kbd>
                      <kbd className="tf-kbd">T</kbd>
                      <kbd className="tf-kbd">L</kbd>
                    </span>
                  </div>
                </div>

                <div className="hotkey-col">
                  <div className="hotkey-col-title">1-Key Rapid Labeling</div>
                  <div className="hotkey-row">
                    <span>Mark Me</span>
                    <span className="hotkey-keys">
                      <kbd className="tf-kbd">M</kbd>
                    </span>
                  </div>
                  <div className="hotkey-row">
                    <span>Mark Not Me (Agent)</span>
                    <span className="hotkey-keys">
                      <kbd className="tf-kbd">N</kbd>
                    </span>
                  </div>
                  <div className="hotkey-row">
                    <span>Mark Unsure</span>
                    <span className="hotkey-keys">
                      <kbd className="tf-kbd">U</kbd>
                    </span>
                  </div>
                  <div className="hotkey-row">
                    <span>Flag Classifier Rule Bug</span>
                    <span className="hotkey-keys">
                      <kbd className="tf-kbd">B</kbd>
                    </span>
                  </div>
                  <div className="hotkey-row">
                    <span>Cycle SFT / Eval Keep-Drop</span>
                    <span className="hotkey-keys">
                      <kbd className="tf-kbd">S</kbd>
                      <kbd className="tf-kbd">E</kbd>
                    </span>
                  </div>
                </div>

                <div className="hotkey-col">
                  <div className="hotkey-col-title">Batch Selection &amp; Undo</div>
                  <div className="hotkey-row">
                    <span>Toggle select focused item</span>
                    <span className="hotkey-keys">
                      <kbd className="tf-kbd">Space</kbd>
                      <kbd className="tf-kbd">X</kbd>
                    </span>
                  </div>
                  <div className="hotkey-row">
                    <span>Range select 100+ straight items</span>
                    <span className="hotkey-keys">
                      <kbd className="tf-kbd">Shift</kbd>+<kbd className="tf-kbd">Click</kbd>
                    </span>
                  </div>
                  <div className="hotkey-row">
                    <span>Keyboard sweep range select</span>
                    <span className="hotkey-keys">
                      <kbd className="tf-kbd">Shift</kbd>+<kbd className="tf-kbd">J</kbd>/<kbd className="tf-kbd">K</kbd>
                    </span>
                  </div>
                  <div className="hotkey-row">
                    <span>Toggle Auto-Advance (Triage)</span>
                    <span className="hotkey-keys">
                      <kbd className="tf-kbd">A</kbd>
                    </span>
                  </div>
                  <div className="hotkey-row">
                    <span>Instant Undo (single or batch)</span>
                    <span className="hotkey-keys">
                      <kbd className="tf-kbd">Z</kbd>
                    </span>
                  </div>
                </div>
              </div>
            </div>
          </motion.div>
        </motion.div>
      )}
    </AnimatePresence>
  );
};
