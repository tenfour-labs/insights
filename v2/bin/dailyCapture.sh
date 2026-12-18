#!/usr/bin/env bash
set -euo pipefail

# TF Insights daily local raw lake capture (read-only on live sources, write-once into lake/raw/).
# Supports --dry-run to validate all configured sources without writing files.
# Supports --skip-personal-history to leave out browser, shell, app-usage, and VS Code history.

DRY_RUN=0
SKIP_PERSONAL=0
for arg in "$@"; do
  case "$arg" in
    --dry-run)
      DRY_RUN=1
      ;;
    --skip-personal-history)
      SKIP_PERSONAL=1
      ;;
    -h|--help)
      echo "Usage: $0 [--dry-run] [--skip-personal-history]"
      exit 0
      ;;
    *)
      echo "Unknown option: $arg" >&2
      exit 2
      ;;
  esac
done

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
V2_DIR="${TF_V2_DIR:-$(cd "${SCRIPT_DIR}/.." && pwd)}"
PYTHON_BIN="${TF_PYTHON_BIN:-${V2_DIR}/.venv/bin/python}"
if [[ ! -x "$PYTHON_BIN" ]]; then
  PYTHON_BIN="$(command -v python3 || echo /usr/bin/python3)"
fi
CAPTURE_PY="${V2_DIR}/lake/captureRaw.py"
TOMBSTONES_PY="${V2_DIR}/lake/tombstones.py"
LAKE_DIR="${TF_LAKE_DIR:-${HOME}/data/aiCorpus/lake}"
LAKE_RAW="${LAKE_DIR}/raw"
DAY_TAG="$(date +%Y%m%d)"
SNAP_NAME="${DAY_TAG}_daily"
if [[ -e "${LAKE_RAW}/${SNAP_NAME}" || -e "${LAKE_RAW}/${SNAP_NAME}.partial" ]]; then
  SNAP_NAME="${DAY_TAG}_$(date +%H%M%S)_daily"
fi

SOURCES=(
  macLive/claudeProjects
  macLive/claudeHistory.jsonl
  macLive/claudeTeams
  macLive/claudeHandoffs
  macLive/claudeDesktopLocalAgentSessions
  macLive/claudeDesktopCodeSessions
  macLive/codexSessions
  macLive/codexArchivedSessions
  macLive/codexHistory.jsonl
  macLive/codexState.sqlite
  macLive/codexThreadHistory.sqlite
  macLive/antigravityCliTranscripts
  macLive/antigravityConversations
  macLive/antigravityIdeTranscripts
  macLive/antigravityIdeConversations
  macLive/teamupRuns
  macLive/teamupBoards
  macLive/liveTelemetry.sqlite
  macLive/passthroughJournals
  macLive/hermesState.sqlite
  macLive/hermesSessions
  macLive/geminiTmp
  macLive/geminiHistory
  macLive/grokSessions
  macLive/opencodeDb.sqlite
  macLive/opencodePromptHistory.jsonl
  macTelemetry/knowledgeC.db
  macTelemetry/browserHistory
  macTelemetry/zshHistory
  macTelemetry/zshSessionsHistory
  macTelemetry/vscodeLocalHistory
  macLive/contextModeDbs
  macLive/claudeFileHistory
  macLive/codexLogs.sqlite
  macLive/skydiveTasks
  macLive/skydiveActivity.sqlite
  macTelemetry/skysightSegments
  macTelemetry/skydiveApprovals
  macTelemetry/skydiveAnalytics.sqlite
  macTelemetry/skysightSettings.json
  macTelemetry/skydivePreferences.plist
)

# These sources hold personal history that no agent wrote. The default run captures them.
PERSONAL_SOURCES=" macTelemetry/knowledgeC.db macTelemetry/browserHistory macTelemetry/zshHistory macTelemetry/zshSessionsHistory macTelemetry/vscodeLocalHistory "
if [[ "$SKIP_PERSONAL" -eq 1 ]]; then
  KEPT=()
  for source in "${SOURCES[@]}"; do
    [[ "$PERSONAL_SOURCES" == *" ${source} "* ]] || KEPT+=("$source")
  done
  SOURCES=("${KEPT[@]}")
  echo "[dailyCapture] Skipping Chrome and Brave history, zsh history, macOS app usage, and VS Code file history."
else
  echo "[dailyCapture] This run also copies Chrome and Brave history, zsh history, macOS app usage, and VS Code file history to ${LAKE_RAW}. Add --skip-personal-history to leave them out."
fi

# Pass every configured source so the manifest records unavailable stores.
FLAGS=(--skip-missing --signal-empty)
if [[ "$DRY_RUN" -eq 1 ]]; then
  FLAGS+=(--dry-run)
  echo "[dailyCapture] DRY RUN snapshot=${SNAP_NAME} sources=${#SOURCES[@]}"
else
  echo "[dailyCapture] Starting snapshot=${SNAP_NAME} at $(date -u +%Y-%m-%dT%H:%M:%SZ)"
  if [[ "$(uname -s)" == "Darwin" ]]; then
    export TF_LAKE_SEAL_UCHG="${TF_LAKE_SEAL_UCHG:-1}"
  fi
fi

status=0
"$PYTHON_BIN" "$CAPTURE_PY" "${FLAGS[@]}" "$SNAP_NAME" "${SOURCES[@]}" || status=$?
if [[ "$status" -eq 3 ]]; then
  echo "No local sources found. Checked ~/.claude, ~/.codex, ~/.gemini, ~/.hermes, ~/.grok, ~/.local/share/opencode, ~/.teamup, ~/projects/active, and ~/data/aiCorpus/live."
  echo "Checked Skydive tasks in ~/Library/Application Support/com.openai.sky.dive/Tasks, Skydive and Skysight in ~/Library/Group Containers, and local preferences and history."
  echo "Run a task in Skydive or a supported agent, then run dailyCapture.sh again."
  if [[ "$DRY_RUN" -eq 1 ]]; then
    exit 0
  fi
  exit 1
fi
if [[ "$status" -ne 0 ]]; then
  exit "$status"
fi
if [[ "$DRY_RUN" -eq 1 ]]; then
  echo "[dailyCapture] DRY RUN OK"
  exit 0
fi

if [[ -n "${TF_LAKE_DIR:-}" ]]; then
  "$PYTHON_BIN" -c '
import sys
from pathlib import Path
sys.path.insert(0, str(Path(sys.argv[1]).parent))
from tombstones import sync_tombstones
sync_tombstones(manifest_dir=Path(sys.argv[2]))
' "$TOMBSTONES_PY" "$LAKE_DIR/manifest"
else
  "$PYTHON_BIN" "$TOMBSTONES_PY" >/dev/null
fi
echo "[dailyCapture] Completed snapshot=${SNAP_NAME} at $(date -u +%Y-%m-%dT%H:%M:%SZ)"
