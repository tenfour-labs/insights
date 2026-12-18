import React, { useEffect, useState } from "react";
import { AnimatePresence, motion } from "motion/react";
import { Boxes, X } from "lucide-react";
import { DOCK_PRODUCTS, ICONS, IconKey } from "../brandAssets";
import { AtelierIcon } from "./MotionIcons";
import { TENFOUR_GLYPH_REGULAR_PATH, TENFOUR_GLYPH_SMALL_PATH } from "./tenFourGlyphPaths";

/**
 * Authentic TenFour Labs v1.1 disc glyph from tenfourlabsBrandKit/02-glyph.
 * Automatically picks the optical small cut (heavier strokes) for <= 48px
 * and the regular cut for sizes above 48px.
 */
export const TenFourMark: React.FC<{
  size?: number;
  animate?: boolean;
  discFill?: string;
  strokeFill?: string;
}> = ({
  size = 28,
  discFill = "#CF1041",
  strokeFill = "#FFFFFF",
}) => {
  const pathD = size <= 48 ? TENFOUR_GLYPH_SMALL_PATH : TENFOUR_GLYPH_REGULAR_PATH;

  return (
    <svg
      xmlns="http://www.w3.org/2000/svg"
      viewBox="0 0 668 668"
      width={size}
      height={size}
      role="img"
      aria-label="TenFour Labs"
      className="tf-mark-svg"
    >
      <circle cx="334" cy="334" r="334" fill={discFill} />
      <path fill={strokeFill} fillRule="evenodd" d={pathD} />
    </svg>
  );
};

export const TenFourGlyph = TenFourMark;

export const BrandSystemModal: React.FC<{ open: boolean; onClose: () => void }> = ({
  open,
  onClose,
}) => {
  const [tab, setTab] = useState<"modular" | "atlas">("modular");

  useEffect(() => {
    if (!open) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") onClose();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [open, onClose]);

  const iconKeys = Object.keys(ICONS) as IconKey[];

  return (
    <AnimatePresence>
      {open && (
        <motion.div
          className="tf-modal-backdrop"
          onClick={onClose}
          role="dialog"
          aria-modal="true"
          initial={{ opacity: 0 }}
          animate={{ opacity: 1 }}
          exit={{ opacity: 0 }}
          transition={{ duration: 0.2 }}
        >
          <motion.div
            className="tf-modal-sheet"
            onClick={(e) => e.stopPropagation()}
            initial={{ opacity: 0, transform: "scale(0.96) translateY(8px)" }}
            animate={{ opacity: 1, transform: "scale(1) translateY(0px)" }}
            exit={{ opacity: 0, transform: "scale(0.96) translateY(8px)" }}
            transition={{ duration: 0.22, ease: [0.23, 1, 0.32, 1] }}
          >
            <div className="tf-modal-head">
              <div style={{ display: "flex", alignItems: "center", gap: 12 }}>
                <TenFourMark size={22} animate={false} />
                <span className="sheet-heading">TF Insights · Brand System V2.1</span>
                <div className="segmented" style={{ width: 220 }}>
                  <button
                    type="button"
                    className={`seg-btn ${tab === "modular" ? "active" : ""}`}
                    onClick={() => setTab("modular")}
                  >
                    Live Modular Kit
                  </button>
                  <button
                    type="button"
                    className={`seg-btn ${tab === "atlas" ? "active" : ""}`}
                    onClick={() => setTab("atlas")}
                  >
                    Atlas Sheet
                  </button>
                </div>
              </div>
              <button type="button" className="tf-icon-btn sm" onClick={onClose} aria-label="Close">
                <X size={15} />
              </button>
            </div>

            <div className="tf-modal-body">
              {tab === "modular" ? (
                <div className="brand-kit-grid">
                  {/* Live Full-Fill Mascot Cards */}
                  <div className="bk-section">
                    <div className="bk-section-title">
                      5-Group Identity System &amp; Exact Full-Card Fills
                    </div>
                    <div className="bk-mascots-grid">
                      {DOCK_PRODUCTS.map((d) => (
                        <div
                          key={d.key}
                          className={`bk-mascot-card ${d.brand.cardClass}`}
                        >
                          {d.brand.mascotSrc ? (
                            <img
                              src={d.brand.mascotSrc}
                              alt={d.brand.label}
                              width={48}
                              height={48}
                              className="bk-mascot-img"
                            />
                          ) : (
                            <span className="bk-other-glyph">
                              <Boxes size={26} strokeWidth={1.65} />
                            </span>
                          )}
                          <div>
                            <div style={{ fontWeight: 500, fontSize: 13.5 }}>{d.brand.label}</div>
                            <div className="code-mono bk-swatch-meta" style={{ fontSize: 11 }}>
                              {d.brand.swatchNote}
                            </div>
                          </div>
                        </div>
                      ))}
                    </div>
                  </div>

                  {/* Clean Obsidian Lucide Line-Art Icons */}
                  <div className="bk-section">
                    <div className="bk-section-title">
                      Obsidian-Style Clean Line-Art Icons (Hover for animated label reveal)
                    </div>
                    <div className="bk-icons-wrap">
                      {iconKeys.map((k) => (
                        <AtelierIcon
                          key={k}
                          icon={k}
                          title={ICONS[k].label}
                          meta={ICONS[k].accentHex}
                          size={16}
                        />
                      ))}
                    </div>
                  </div>

                  {/* Typography Specimen */}
                  <div className="bk-section">
                    <div className="bk-section-title">Typography Discipline</div>
                    <div className="bk-type-grid">
                      <div className="bk-type-card">
                        <div className="muted" style={{ fontSize: 11.5 }}>
                          Söhne Leicht (300) · Primary Airy Reading Face
                        </div>
                        <div style={{ fontWeight: 300, fontSize: 20, marginTop: 4 }}>
                          Controlled yet articulated Japandi elegance.
                        </div>
                      </div>
                      <div className="bk-type-card">
                        <div className="muted" style={{ fontSize: 11.5 }}>
                          Söhne Buch (400) &amp; Kräftig (500) · UI Controls
                        </div>
                        <div style={{ fontWeight: 400, fontSize: 16, marginTop: 4 }}>
                          Corpus provenance, verified author overrides, and clean session replay.
                        </div>
                      </div>
                      <div className="bk-type-card">
                        <div className="muted" style={{ fontSize: 11.5 }}>
                          Söhne Mono (Numerals ONLY via unicode-range) + SF Mono for raw code
                        </div>
                        <div style={{ marginTop: 4, display: "flex", gap: 16, alignItems: "baseline" }}>
                          <span className="num" style={{ fontSize: 18 }}>
                            3,198,765 · #104 · 14.2
                          </span>
                          <span className="code-mono muted" style={{ fontSize: 12 }}>
                            {`{"authorOverride": "notDarrell"}`}
                          </span>
                        </div>
                      </div>
                    </div>
                  </div>
                </div>
              ) : (
                <>
                  <img
                    src="/brand/tenfourPlatformSystemV2.jpg"
                    alt="TenFour Labs Visual System Poster"
                    className="tf-brand-sheet-img"
                  />
                </>
              )}
            </div>
          </motion.div>
        </motion.div>
      )}
    </AnimatePresence>
  );
};
