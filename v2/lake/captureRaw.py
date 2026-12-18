"""Copy every raw AI-conversation source into the lake as a dated, read-only snapshot.

Usage:  python3 captureRaw.py                      snapshot named with today's local date
        python3 captureRaw.py 20261117             explicit snapshot name
        python3 captureRaw.py 20261110c macLive/dshSessions exportArchives/crossAgent
                                                   a snapshot of only the named sources

What it does, in order:
  1. Copies each source below into  ~/data/aiCorpus/lake/raw/<name>.partial/<group>/<source>
       tree, file, glob   `cp -Rcp`. On APFS this is a clone: it shares disk blocks with the
                          original, takes almost no space, and later edits to the original do
                          not change it.
       sqlite             SQLite's own backup, so a write in progress cannot leave a half-written
                          copy. The copy has the same rows as the original but different bytes,
                          and it is switched out of WAL mode so it opens read-only.
  2. Hashes every copied file (SHA-256) and, where the original still exists, the original too.
     One manifest row per file goes to  ~/data/aiCorpus/lake/manifest/files<name>.jsonl
  3. Renames <name>.partial to <name>, removes write permission from the snapshot and the
     manifest, and records the manifest's own checksum in manifest/SHA256SUMS.

Missing sources fail the run by default. Use --skip-missing for partial installs.
Use --list-existing with source names to print the available keys without copying.
Callers can add --signal-empty to --skip-missing to distinguish an empty run
(exit 3) from a failed capture (exit 1).

Limits to know: the lake sits on the same disk as the originals, so it protects against a
tool deleting its logs, and it does not protect against losing the disk. `.DS_Store` files
are copied with their folders and left out of the manifest.
"""
import errno, glob as globlib, hashlib, json, os, re, shutil, sqlite3, subprocess, sys, tempfile, time
from concurrent.futures import ProcessPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

HOME = os.path.expanduser("~")
LAKE = os.environ.get("TF_LAKE_DIR") or os.path.join(HOME, "data/aiCorpus/lake")
APP = "Library/Application Support"
SKY_SUPPORT = os.environ.get("TF_SKYDIVE_APP_SUPPORT") or f"{APP}/com.openai.sky.dive"
SKY_GROUP = os.environ.get("TF_SKYDIVE_GROUP_DIR") or "Library/Group Containers/2DC432GLL2.com.openai.sky.Skydive"
CUA_GROUP = os.environ.get("TF_CUA_GROUP_DIR") or "Library/Group Containers/2DC432GLL2.com.openai.sky.CUAService"
_SNAPSHOT_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
TCC_OPTIONAL_GROUPS = frozenset({"macTelemetry"})
TCC_OPTIONAL_SOURCES = frozenset({"macLive/skydiveActivity.sqlite"})
CHAT_SITES = ("chatgpt.com", "claude.ai", "www.kimi.com", "kimi.com", "grok.com", "www.perplexity.ai",
              "console.perplexity.ai", "gemini.google.com")

# (group, name, origin path relative to ~ or a list of glob patterns, kind)
# kind: tree | file | sqlite | glob | sqliteGlob
SOURCES = [
    # Everything the 2026-11-10 sweep gathered from the Mac, fg-backstage, the Windows
    # drive, the Crucial X10 backups, and the account exports.
    ("gathered", "claudeHistoryReview", "claudeHistoryReview", "tree"),
    # Live folders on this Mac.
    ("macLive", "claudeProjects", ".claude/projects", "tree"),
    ("macLive", "claudeHistory.jsonl", ".claude/history.jsonl", "file"),
    ("macLive", "claudeFileHistory", ".claude/file-history", "tree"),
    ("macLive", "claudeInstructionBackups", ".claude/backups", "tree"),
    ("macLive", "codexSessions", ".codex/sessions", "tree"),
    ("macLive", "codexArchivedSessions", ".codex/archived_sessions", "tree"),
    ("macLive", "codexHistory.jsonl", ".codex/history.jsonl", "file"),
    ("macLive", "codexMemories", ".codex/memories", "tree"),
    ("macLive", "codexThreadHistory.sqlite", ".codex/thread_history_1.sqlite", "sqlite"),
    ("macLive", "codexState.sqlite", ".codex/state_5.sqlite", "sqlite"),
    ("macLive", "codexLogs.sqlite", ".codex/logs_2.sqlite", "sqlite"),
    ("macLive", "codexDictationHistory", ".codex/dictation-history", "tree"),
    ("macLive", "codexTranscriptionHistory.jsonl", ".codex/transcription-history.jsonl", "file"),
    ("macLive", "codexAttachments", ".codex/attachments", "tree"),
    ("macLive", "codexSessionIndex.jsonl", ".codex/session_index.jsonl", "file"),
    ("macLive", "codexChatgptProjects", ".codex/.chatgpt-projects", "tree"),
    ("macLive", "codexDrafts", ".codex/drafts", "tree"),
    ("macLive", "codexMemories1.sqlite", ".codex/memories_1.sqlite", "sqlite"),
    ("macLive", "codexMemoriesV2.sqlite", ".codex/memories_v2_1.sqlite", "sqlite"),
    ("macLive", "codexGoals.sqlite", ".codex/goals_1.sqlite", "sqlite"),
    ("macLive", "codexAppDb.sqlite", ".codex/sqlite/codex.db", "sqlite"),
    ("macLive", "codexExternalImports.json", ".codex/external_agent_session_imports.json", "file"),
    ("macLive", "codexCoworkImportHistory.json", ".codex/claude-cowork-import-history.json", "file"),
    ("macLive", "codexRealtimeVoiceContinuity.json", ".codex/realtime-voice-continuity.json", "file"),
    ("macLive", "codexArtifactSessions", f"{APP}/Codex/artifact-sessions", "tree"),
    ("macLive", "claudeDesktopLocalAgentSessions", f"{APP}/Claude/local-agent-mode-sessions", "tree"),
    ("macLive", "claudeDesktopCodeSessions", f"{APP}/Claude/claude-code-sessions", "tree"),
    ("macLive", "grokSessions", ".grok/sessions", "tree"),
    ("macLive", "geminiHistory", ".gemini/history", "tree"),
    ("macLive", "geminiTmp", ".gemini/tmp", "tree"),
    ("macLive", "hermesState.sqlite", ".hermes/state.db", "sqlite"),
    ("macLive", "hermesSessions", ".hermes/sessions", "tree"),
    ("macLive", "dshSessions", f"{APP}/DSH-OxAlpha-Performance/sessions", "tree"),
    ("macLive", "dshAttachments", f"{APP}/DSH-OxAlpha-Performance/attachments", "tree"),
    ("macLive", "dshStorages", f"{APP}/DSH-OxAlpha-Performance/storages", "tree"),
    ("macLive", "dshSessionIndex.sqlite", f"{APP}/DSH-OxAlpha-Performance/session-index.sqlite", "sqlite"),
    ("macLive", "opencodePromptHistory.jsonl", ".local/state/opencode/prompt-history.jsonl", "file"),
    ("macLive", "opencodeDb.sqlite", ".local/share/opencode/opencode.db", "sqlite"),
    ("macLive", "omnigentHistory", ".omnigent_history", "file"),
    ("macLive", "vmlxChats.sqlite", f"{APP}/vmlx/chats.db", "sqlite"),
    ("macLive", "claudeTeams", ".claude/teams", "tree"),
    ("macLive", "claudeHandoffs", ".claude/handoffs", "tree"),
    ("macLive", "antigravityBrain", ".gemini/antigravity-cli/brain", "tree"),
    ("macLive", "antigravityCliTranscripts", [
        ".gemini/antigravity-cli/brain/*/.system_generated/logs/transcript*.jsonl",
        ".gemini/antigravity-cli/brain/*/.system_generated/swarm/*",
    ], "glob"),
    ("macLive", "antigravityConversations", [".gemini/antigravity-cli/conversations/*.db"], "sqliteGlob"),
    ("macLive", "antigravityIdeBrain", ".gemini/antigravity/brain", "tree"),
    ("macLive", "antigravityIdeTranscripts", [
        ".gemini/antigravity/brain/*/.system_generated/logs/transcript*.jsonl",
        ".gemini/antigravity/brain/*/.system_generated/swarm/*",
    ], "glob"),
    ("macLive", "antigravityIdeConversations", [".gemini/antigravity/conversations/*.db"], "sqliteGlob"),
    ("macLive", "teamupRuns", ["projects/active", "."], "teamupRunsWalk"),
    ("macLive", "teamupBoards", ["projects/active", "."], "teamupBoardsWalk"),
    ("macLive", "liveTelemetry.sqlite", "data/aiCorpus/live/telemetry.sqlite", "sqlite"),
    ("macLive", "passthroughJournals", [
        "data/aiCorpus/live/passthrough/*.jsonl*",
        "data/aiCorpus/live/passthrough/*/*.jsonl*",
        "projects/active/*/.teamup/passthrough/*/*.jsonl*",
        ".gemini/antigravity-cli/brain/*/scratch/*/journal_*.jsonl*",
    ], "glob"),
    ("macLive", "contextModeDbs", [
        ".context-mode/projects/*/context.db",
        ".context-mode/*/context.db",
    ], "sqliteGlob"),
    # Skydive (OpenAI macOS computer-use agent) live tasks, expiring 7-day history, and input stats.
    ("macLive", "skydiveTasks", [
        f"{globlib.escape(SKY_SUPPORT)}/Tasks/*/primary.sqlite3",
    ], "sqliteGlob"),
    ("macLive", "skydiveActivity.sqlite", f"{SKY_GROUP}/Library/Application Support/LocalInputStatistics/activity.sqlite3", "sqlite"),
    # Expiring macOS, browser, shell, Skysight desktop observations, and editor telemetry stores.
    ("macTelemetry", "skysightSegments", f"{CUA_GROUP}/Library/Caches/ComputerUse/Skysight/segments", "tree"),
    ("macTelemetry", "skydiveApprovals", [
        f"{globlib.escape(CUA_GROUP)}/Library/Application Support/Software/ComputerUseAppApprovals.json",
        f"{globlib.escape(CUA_GROUP)}/Library/Application Support/Software/MessagesReadDecisions.json",
        f"{globlib.escape(CUA_GROUP)}/Library/Application Support/Software/MessagesSendApprovals.json",
    ], "glob"),
    ("macTelemetry", "skydiveAnalytics.sqlite", f"{CUA_GROUP}/Library/Application Support/Software/Analytics.db", "sqlite"),
    ("macTelemetry", "skysightSettings.json", os.environ.get("TF_SKYSIGHT_SETTINGS_PATH") or ".codex/skysight/settings.json", "file"),
    ("macTelemetry", "skydivePreferences.plist", os.environ.get("TF_SKYDIVE_PREFS_PATH") or "Library/Preferences/com.openai.sky.dive.plist", "file"),
    ("macTelemetry", "knowledgeC.db", f"{APP}/Knowledge/knowledgeC.db", "sqlite"),
    ("macTelemetry", "browserHistory", [
        f"{APP}/BraveSoftware/Brave-Browser/*/History",
        f"{APP}/Google/Chrome/*/History",
    ], "sqliteGlob"),
    ("macTelemetry", "zshHistory", ".zsh_history", "file"),
    ("macTelemetry", "zshSessionsHistory", [".zsh_sessions/*.history"], "glob"),
    ("macTelemetry", "vscodeLocalHistory", f"{APP}/Code/User/History", "tree"),
    # Stores that cannot be read today (encrypted or browser cache format), kept as found.
    ("opaque", "raycastAi", [f"{APP}/com.raycast.macos/ai.db*"], "glob"),
    ("opaque", "browserIndexedDb", [f"{APP}/{b}/IndexedDB/https_{site}_*"
                                    for b in ("Google/Chrome/*", "BraveSoftware/Brave-Browser/*",
                                              "com.openai.atlas/browser-data/host/*")
                                    for site in CHAT_SITES], "glob"),
    # Sessions set aside during the 2026-10-11 agent cleanup.
    ("archives", "agentCleanup20261011SessionHistory", "archive/2026-10-11-agentCleanup/sessionHistory", "tree"),
    # Staging folders from the August 2026 warehouse attempt, and that attempt's database.
    ("augustStaging", "corpusStaging", "data/corpusStaging", "tree"),
    ("augustStaging", "g5Exports", "projects/active/corpus-warehouse/corpus-staging", "tree"),
    ("augustStaging", "augustWarehouse.sqlite", "projects/active/corpus-warehouse/warehouse/corpus.db", "sqlite"),
    # Account export archives, kept whole (attachments, images, voice audio). Matched by
    # pattern so a newly downloaded export is picked up without editing this file.
    ("exportArchives", "preStrip20260420", "archive/legacyArchives/backups/2026-04-20-pre-strip", "tree"),
    ("exportArchives", "jobopsMiningExports", "archive/sequestered/jobopsMiningExports", "tree"),
    ("exportArchives", "dataImports", "data/imports", "tree"),
    ("exportArchives", "downloadedExports", ["Downloads/manifest-*.json", "Downloads/data-*-batch-*.zip",
                                             "Downloads/conversations*.zip", "Downloads/*-000.zip",
                                             "Downloads/claude-memory-*.zip", "Downloads/cross-agent-insights*.zip",
                                             "Downloads/*chatgpt*export*", "Downloads/takeout-*.zip",
                                             "scratch/inbox/*/data-*-batch-*.zip"], "glob"),
    # OpenAI account exports as downloaded (ChatGPT and Codex): <64 hex>-<date>-<time>-<id>.zip
    # plus per-account or top-level drop folders under Downloads/exports*/openai/
    ("exportArchives", "openaiAccountExports", [
        "Downloads/[0-9a-f]*-20[0-9][0-9]-[0-9][0-9]-[0-9][0-9]-[0-9][0-9]-[0-9][0-9]-[0-9][0-9]-*.zip",
        "Downloads/openAI_*_files.zip",
        "Downloads/exports*/openai/*.zip",
        "Downloads/exports*/openai/*.json",
        "Downloads/exports*/openai/*/*.zip",
        "Downloads/exports*/openai/*/*.json",
        "data/aiCorpus/staging/fgBackstageSync/openaiDownloads/*.zip",
    ], "glob"),
    # Anthropic account exports as downloaded (claude.ai + claude_code_cloud across all accounts)
    # Supports monolithic data-*-batch-*.zip and split category zips in Downloads/exports*/anthropic/
    ("exportArchives", "anthropicAccountExports", [
        "Downloads/data-*-batch-*.zip",
        "Downloads/*claude*export*.zip",
        "Downloads/*anthropic*export*.zip",
        "Downloads/claude_code_cloud-*.zip",
        "Downloads/claude-memory-*.zip",
        "Downloads/exports*/anthropic/*.zip",
        "Downloads/exports*/anthropic/*.json",
        "Downloads/exports*/anthropic/*/*.zip",
        "Downloads/exports*/anthropic/*/*.json",
    ], "glob"),
    # Google Takeout / Gemini Web / AI Studio exports across all accounts
    ("exportArchives", "googleTakeoutExports", [
        "Downloads/takeout-*.zip",
        "Downloads/exports*/googleTakeout/*.zip",
        "Downloads/exports*/googleTakeout/*.tgz",
        "Downloads/exports*/googleTakeout/*.json",
        "Downloads/exports*/googleTakeout/*.html",
        "Downloads/exports*/googleTakeout/*/*.zip",
        "Downloads/exports*/googleTakeout/*/*.tgz",
        "Downloads/exports*/googleTakeout/*/*.json",
        "Downloads/exports*/googleTakeout/*/*.html",
    ], "glob"),
    # Conversations saved by hand or by an export skill, from tools with no account export on disk.
    ("savedTranscripts", "crossAgent", "crossAgent", "tree"),
    ("savedTranscripts", "inboxTranscripts", ["scratch/inbox/*/*[Tt]ranscript*.md", "scratch/inbox/*/*digital-dna*",
                                              "scratch/inbox/*/Kimi_Agent_*.zip"], "glob"),
    # Instruction files Darrell wrote by hand for his agents.
    ("instructionFiles", "agentOSHumanWritten", "projects/active/agentOS/humanWritten", "tree"),
    ("instructionFiles", "agentOSMaster", "projects/active/agentOS/master", "tree"),
    # Remote Linux host fg-backstage (staged locally via rsync + SQLite online backup before sealing).
    ("fgBackstage", "claudeProjects", "data/aiCorpus/staging/fgBackstageSync/claudeProjects", "tree"),
    ("fgBackstage", "claudeHistory.jsonl", "data/aiCorpus/staging/fgBackstageSync/claudeHistory.jsonl", "file"),
    ("fgBackstage", "claudeDesktopCodeSessions", "data/aiCorpus/staging/fgBackstageSync/claudeDesktopCodeSessions", "tree"),
    ("fgBackstage", "codexSessions", "data/aiCorpus/staging/fgBackstageSync/codexSessions", "tree"),
    ("fgBackstage", "codexArchivedSessions", "data/aiCorpus/staging/fgBackstageSync/codexArchivedSessions", "tree"),
    ("fgBackstage", "codexHistory.jsonl", "data/aiCorpus/staging/fgBackstageSync/codexHistory.jsonl", "file"),
    ("fgBackstage", "codexState.sqlite", "data/aiCorpus/staging/fgBackstageSync/sqlite/codexState.sqlite", "sqlite"),
    ("fgBackstage", "codexThreadHistory.sqlite", "data/aiCorpus/staging/fgBackstageSync/sqlite/codexThreadHistory.sqlite", "sqlite"),
    ("fgBackstage", "codexAppDb.sqlite", "data/aiCorpus/staging/fgBackstageSync/sqlite/codexAppDb.sqlite", "sqlite"),
    ("fgBackstage", "codexMemories", "data/aiCorpus/staging/fgBackstageSync/codexMemories", "tree"),
    ("fgBackstage", "codexMemories1.sqlite", "data/aiCorpus/staging/fgBackstageSync/sqlite/codexMemories1.sqlite", "sqlite"),
    ("fgBackstage", "codexGoals.sqlite", "data/aiCorpus/staging/fgBackstageSync/sqlite/codexGoals.sqlite", "sqlite"),
    ("fgBackstage", "codexSessionIndex.jsonl", "data/aiCorpus/staging/fgBackstageSync/codexSessionIndex.jsonl", "file"),
    ("fgBackstage", "codexTranscriptionHistory.jsonl", "data/aiCorpus/staging/fgBackstageSync/codexTranscriptionHistory.jsonl", "file"),
    ("fgBackstage", "hermesState.sqlite", "data/aiCorpus/staging/fgBackstageSync/sqlite/hermesState.sqlite", "sqlite"),
    ("fgBackstage", "hermesSessions", "data/aiCorpus/staging/fgBackstageSync/hermesSessions", "tree"),
    ("fgBackstage", "grokSessions", "data/aiCorpus/staging/fgBackstageSync/grokSessions", "tree"),
    ("fgBackstage", "openclaw", "data/aiCorpus/staging/fgBackstageSync/sqlite/openclaw", "tree"),
    ("fgBackstage", "openclawAgents", "data/aiCorpus/staging/fgBackstageSync/openclaw/agents", "tree"),
    ("fgBackstage", "cursorLinux", "data/aiCorpus/staging/fgBackstageSync/sqlite/cursorLinux", "tree"),
    ("fgBackstage", "antigravityBrain", "data/aiCorpus/staging/fgBackstageSync/antigravityBrain", "tree"),
    ("fgBackstage", "antigravityConversations", "data/aiCorpus/staging/fgBackstageSync/sqlite/antigravityConversations", "tree"),
    ("fgBackstage", "antigravityConversationSummaries.sqlite", "data/aiCorpus/staging/fgBackstageSync/sqlite/antigravityConversationSummaries.sqlite", "sqlite"),
    ("fgBackstage", "antigravityIdeBrain", "data/aiCorpus/staging/fgBackstageSync/antigravityIdeBrain", "tree"),
    ("fgBackstage", "antigravityIdeConversations", "data/aiCorpus/staging/fgBackstageSync/sqlite/antigravityIdeConversations", "tree"),
    ("fgBackstage", "antigravityIdeConversationSummaries.sqlite", "data/aiCorpus/staging/fgBackstageSync/sqlite/antigravityIdeConversationSummaries.sqlite", "sqlite"),
]


def sha_of(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 22), b""):
            h.update(block)
    return h.hexdigest()


def sqlite_coverage(path, origin):
    """Extract earliest/latest UTC timestamps and row counts for rolling SQLite stores."""
    try:
        con = sqlite3.connect(f"file:{quote(path)}?mode=ro&immutable=1", uri=True)
        tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        info = None
        if "visits" in tables and "urls" in tables:
            # Chromium visit_time: microseconds since 1601-01-01 UTC
            CHROMIUM_EPOCH_OFFSET = 11644473600
            row = con.execute(
                "SELECT COUNT(*), MIN(visit_time), MAX(visit_time) FROM visits WHERE visit_time > 0"
            ).fetchone()
            url_count = con.execute("SELECT COUNT(*) FROM urls").fetchone()[0]
            earliest = (
                datetime.fromtimestamp(row[1] / 1e6 - CHROMIUM_EPOCH_OFFSET, tz=timezone.utc).isoformat(timespec="seconds")
                if row and row[1] else None
            )
            latest = (
                datetime.fromtimestamp(row[2] / 1e6 - CHROMIUM_EPOCH_OFFSET, tz=timezone.utc).isoformat(timespec="seconds")
                if row and row[2] else None
            )
            profile = os.path.basename(os.path.dirname(origin))
            browser = os.path.basename(os.path.dirname(os.path.dirname(origin)))
            info = {
                "storeType": "chromiumHistory",
                "browser": browser,
                "profile": profile,
                "visitRows": row[0] if row else 0,
                "urlRows": url_count,
                "earliestUtc": earliest,
                "latestUtc": latest,
            }
        elif "ZOBJECT" in tables:
            # Core Data timestamps: seconds since 2001-01-01 UTC (filter out distantPast/distantFuture sentinels)
            APPLE_EPOCH_OFFSET = 978307200
            all_row = con.execute(
                "SELECT COUNT(*), MIN(ZSTARTDATE), MAX(ZENDDATE) FROM ZOBJECT "
                "WHERE ZSTARTDATE BETWEEN 0 AND 4102444800 AND ZENDDATE BETWEEN 0 AND 4102444800"
            ).fetchone()
            app_row = con.execute(
                "SELECT COUNT(*), MIN(ZSTARTDATE), MAX(ZENDDATE) FROM ZOBJECT "
                "WHERE ZSTREAMNAME = '/app/usage' AND ZSTARTDATE BETWEEN 0 AND 4102444800 AND ZENDDATE BETWEEN 0 AND 4102444800"
            ).fetchone()
            def fmt_apple(v):
                return datetime.fromtimestamp(v + APPLE_EPOCH_OFFSET, tz=timezone.utc).isoformat(timespec="seconds") if v is not None else None
            info = {
                "storeType": "knowledgeC",
                "totalRows": all_row[0] if all_row else 0,
                "earliestUtc": fmt_apple(all_row[1]) if all_row else None,
                "latestUtc": fmt_apple(all_row[2]) if all_row else None,
                "appUsageRows": app_row[0] if app_row else 0,
                "appUsageEarliestUtc": fmt_apple(app_row[1]) if app_row else None,
                "appUsageLatestUtc": fmt_apple(app_row[2]) if app_row else None,
            }
        con.close()
        return info
    except Exception as e:
        return {"coverageError": repr(e)}


def inspect(args):
    """Hash one lake file and, when it still exists, its origin."""
    path, origin, kind, copy_method = args
    try:
        if os.path.islink(path):
            return path, {"symlinkTo": os.readlink(path)}
        st = os.lstat(path)
        row = {"bytes": st.st_size, "sha256": sha_of(path),
               "mtimeUtc": datetime.fromtimestamp(st.st_mtime, timezone.utc).isoformat(timespec="seconds")}
        if os.path.isfile(origin) and not os.path.islink(origin):
            if kind == "sqlite":           # rows are equal, bytes are not: record the origin's own facts
                ost = os.stat(origin)
                row.update(copiedWith=copy_method or "sqlite backup", originSha256=sha_of(origin),
                           originMtimeUtc=datetime.fromtimestamp(ost.st_mtime, timezone.utc).isoformat(timespec="seconds"))
                cov = sqlite_coverage(path, origin)
                if cov:
                    row["sqliteCoverage"] = cov
            else:
                row["matchesOrigin"] = sha_of(origin) == row["sha256"]   # false = origin was written after the copy
        else:
            row["originGone"] = True
        return path, row
    except Exception as e:                 # recorded in the manifest, never hidden
        return path, {"error": repr(e)}


def _backup_sqlite_file(src, dst):
    con = sqlite3.connect(f"file:{quote(src)}?mode=ro", uri=True, timeout=1.0)
    try:
        # Probe read lock first because con.backup() retries SQLITE_BUSY indefinitely
        # when a live browser holds an exclusive lock on the database.
        con.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
    except Exception:
        con.close()
        raise
    if os.path.exists(dst):
        os.remove(dst)
    out = sqlite3.connect(dst)
    try:
        con.backup(out)
        out.execute("pragma journal_mode=delete")
        check = out.execute("pragma quick_check").fetchone()
        if not check or check[0] != "ok":
            raise RuntimeError(f"SQLite quick_check failed for {dst}: {check}")
    finally:
        out.close()
        con.close()


def copy_sqlite(src, dst):
    """Copy an active SQLite database safely using SQLite's online backup API.

    Falls back to cloning src plus companion -wal/-shm/-journal files into a
    temporary directory when a live process (such as Chrome) holds an exclusive
    lock on the original database, then runs SQLite backup + quick_check on the
    staged clone.
    """
    try:
        _backup_sqlite_file(src, dst)
        return "sqlite backup"
    except sqlite3.OperationalError:
        with tempfile.TemporaryDirectory(prefix="sqliteStage_") as tmpdir:
            base = os.path.basename(src)
            staged = os.path.join(tmpdir, base)
            for suffix in ("", "-wal", "-shm", "-journal"):
                s = src + suffix
                if os.path.exists(s):
                    d = staged + suffix
                    res = subprocess.run(["cp", "-c", s, d], capture_output=True)
                    if res.returncode != 0:
                        shutil.copy2(s, d)
            if os.path.exists(dst):
                os.remove(dst)
            # Open read-write on the private staged copy so SQLite can cleanly replay
            # any rollback journal or WAL before backing up to dst.
            con = sqlite3.connect(staged, timeout=5.0)
            out = sqlite3.connect(dst)
            try:
                con.backup(out)
                out.execute("pragma journal_mode=delete")
                check = out.execute("pragma quick_check").fetchone()
                if not check or check[0] != "ok":
                    raise RuntimeError(f"SQLite quick_check failed after staged backup of {src}: {check}")
            finally:
                out.close()
                con.close()
            return "sqlite backup (staged clone)"


TEAMUP_PRUNE_DIRS = {
    "node_modules", ".worktrees", ".git", "target", "dist", "__pycache__",
    ".next", ".wrangler", ".cache", "vendor", "Pods", ".playwright-cli",
}


def find_teamup_targets(roots, target_name):
    """Recursively locate `.teamup/<target_name>` across project roots plus `~/.teamup`."""
    found = set()
    for rel_root in roots:
        if rel_root == ".":
            cand = os.path.join(HOME, ".teamup", target_name)
            if os.path.exists(cand):
                found.add(cand)
            continue
        base = os.path.join(HOME, rel_root)
        if not os.path.isdir(base):
            continue
        for dp, dirnames, _ in os.walk(base):
            if ".teamup" in dirnames:
                cand = os.path.join(dp, ".teamup", target_name)
                if os.path.exists(cand):
                    found.add(cand)
            dirnames[:] = [
                d for d in dirnames
                if d != ".teamup"
                and d not in TEAMUP_PRUNE_DIRS
                and not d.startswith(".venv")
            ]
    if target_name == "board.sqlite":
        muse_board = os.path.join(HOME, "projects", "active", "muse", "board", "board.sqlite")
        if os.path.isfile(muse_board):
            found.add(muse_board)
    return sorted(found)


def is_permission_error(exc):
    """Return True when an exception indicates OS/TCC permission denial."""
    if isinstance(exc, PermissionError):
        return True
    if isinstance(exc, OSError) and exc.errno in (errno.EPERM, errno.EACCES):
        return True
    if isinstance(exc, subprocess.CalledProcessError):
        msg = f"{exc.stderr or ''} {exc.output or ''}".lower()
        return "operation not permitted" in msg or "permission denied" in msg
    return False


def _remove_partial_target(path):
    if os.path.islink(path) or os.path.isfile(path):
        try:
            os.remove(path)
        except OSError:
            pass
    elif os.path.isdir(path):
        try:
            shutil.rmtree(path)
        except OSError:
            pass


def _copy_tree_or_file(src, dst, capture_stderr=False):
    if sys.platform == "darwin":
        if capture_stderr:
            subprocess.run(["cp", "-Rcp", src, dst], check=True, capture_output=True, text=True)
        else:
            subprocess.run(["cp", "-Rcp", src, dst], check=True)
        return
    if os.path.isdir(src) and not os.path.islink(src):
        shutil.copytree(src, dst, symlinks=True, copy_function=shutil.copy2)
    else:
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        shutil.copy2(src, dst, follow_symlinks=False)


def _validate_snapshot_name(name: str) -> str:
    """Validate that a snapshot name is a single safe portable path component."""
    if not isinstance(name, str) or not _SNAPSHOT_NAME_RE.fullmatch(name) or ".." in name:
        raise ValueError(
            f"Invalid snapshot name {name!r}: must match ^[A-Za-z0-9][A-Za-z0-9._-]{{0,127}}$ with no '..'."
        )
    return name


def _glob_prefix_dir(full_pattern):
    parts = full_pattern.split(os.sep)
    prefix_parts = []
    for part in parts:
        if globlib.has_magic(part):
            break
        prefix_parts.append(part)
    prefix = os.sep.join(prefix_parts)
    if full_pattern.startswith(os.sep) and not prefix.startswith(os.sep):
        prefix = os.sep + prefix
    return prefix


def _glob_with_permission_check(patterns, home_dir):
    matches = set()
    denied = []
    seen_denied = set()
    for pat in patterns:
        full_pat = os.path.join(home_dir, pat)
        if not globlib.has_magic(full_pat):
            try:
                os.stat(full_pat)
            except (FileNotFoundError, NotADirectoryError):
                continue
            except OSError as exc:
                if is_permission_error(exc) and full_pat not in seen_denied:
                    seen_denied.add(full_pat)
                    denied.append((full_pat, exc))
                continue
            matches.add(full_pat)
            continue
        prefix = _glob_prefix_dir(full_pat)
        if prefix:
            try:
                st = os.stat(prefix)
            except (FileNotFoundError, NotADirectoryError):
                continue
            except OSError as exc:
                if is_permission_error(exc) and prefix not in seen_denied:
                    seen_denied.add(prefix)
                    denied.append((prefix, exc))
                continue
            if os.path.isdir(prefix):
                try:
                    entries = os.listdir(prefix)
                except OSError as exc:
                    if is_permission_error(exc) and prefix not in seen_denied:
                        seen_denied.add(prefix)
                        denied.append((prefix, exc))
                    continue
                # Also probe immediate child dirs if pattern descends below wildcard (e.g. Chrome/*/History).
                tail = os.path.relpath(full_pat, prefix)
                if os.sep in tail:
                    for entry in entries:
                        child = os.path.join(prefix, entry)
                        if os.path.isdir(child):
                            try:
                                os.listdir(child)
                            except OSError as exc:
                                if is_permission_error(exc) and child not in seen_denied:
                                    seen_denied.add(child)
                                    denied.append((child, exc))
        for m in globlib.glob(full_pat):
            matches.add(m)
    return sorted(matches), denied


def _record_permission_gap(gaps, group, sname, key, origin_path, source_kind, exc):
    entry = {
        "kind": "permission_gap",
        "group": group,
        "source": sname,
        "key": key,
        "originPath": origin_path,
        "sourceKind": source_kind,
        "error": repr(exc),
        "reason": "macos_tcc_permission_denied",
        "recordedAtUtc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    gaps.append(entry)
    print(f"  permission_gap {key} ({origin_path}): {exc}  [recorded in manifest.json]", flush=True)


def _source_matches(rel, kind):
    if kind == "teamupRunsWalk":
        return find_teamup_targets(rel, "runs"), []
    if kind == "teamupBoardsWalk":
        return find_teamup_targets(rel, "board.sqlite"), []
    if kind in ("glob", "sqliteGlob"):
        return _glob_with_permission_check(rel, HOME)
    path = os.path.join(HOME, rel)
    try:
        os.stat(path)
    except (FileNotFoundError, NotADirectoryError):
        return [], []
    except PermissionError as exc:
        return [], [(path, exc)]
    return [path], []


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    skip_missing = "--skip-missing" in argv
    list_existing = "--list-existing" in argv
    empty_status = 3 if skip_missing and "--signal-empty" in argv else 1
    argv = [a for a in argv if a not in ("--skip-missing", "--list-existing", "--signal-empty")]
    dry_run = False
    seal_uchg = os.environ.get("TF_LAKE_SEAL_UCHG", "").strip() in ("1", "true", "yes")
    if "--dry-run" in argv:
        dry_run = True
        argv = [a for a in argv if a != "--dry-run"]
    if "--uchg" in argv:
        seal_uchg = True
        argv = [a for a in argv if a != "--uchg"]
    known = {f"{g}/{n}" for g, n, _, _ in SOURCES}
    only = set(argv if list_existing else argv[1:])
    if only - known:
        sys.exit("Unknown source name(s): " + ", ".join(sorted(only - known)) + "\nKnown: " + ", ".join(sorted(known)))
    if list_existing:
        for group, sname, rel, kind in SOURCES:
            key = f"{group}/{sname}"
            if not only or key in only:
                matches, denied = _source_matches(rel, kind)
                if matches or denied:  # Keep permission gaps visible to capture.
                    print(key)
        return
    name = argv[0] if len(argv) > 0 else datetime.now().strftime("%Y%m%d")
    try:
        name = _validate_snapshot_name(name)
    except ValueError as exc:
        sys.exit(str(exc))
    raw_root = Path(LAKE, "raw").resolve()
    manifest_root = Path(LAKE, "manifest").resolve()
    final_path = (raw_root / name).resolve()
    part_path = (raw_root / f"{name}.partial").resolve()
    manifest_path = (manifest_root / f"files{name}.jsonl").resolve()
    if not (
        final_path.is_relative_to(raw_root)
        and part_path.is_relative_to(raw_root)
        and manifest_path.is_relative_to(manifest_root)
    ):
        sys.exit(f"Snapshot '{name}' escapes configured lake directories.")
    final = str(final_path)
    part = str(part_path)
    manifest = str(manifest_path)
    if not dry_run and (os.path.exists(final) or os.path.exists(part) or os.path.exists(manifest)):
        sys.exit(f"Snapshot '{name}' already exists (or a crashed run left {part}). Pick another name.")
    staged = False
    published = False
    manifest_published = False
    tmp_manifest = manifest + ".partial"
    tmp_manifest_created = False
    captured_sources = []
    work, missing, permission_gaps = [], [], []  # work: (lake path, origin path, kind, copy_method)
    try:
        for group, sname, rel, kind in SOURCES:
            key = f"{group}/{sname}"
            if only and key not in only:
                continue
            allow_tcc_gap = (group in TCC_OPTIONAL_GROUPS) or (key in TCC_OPTIONAL_SOURCES)
            dst = os.path.join(part, group, sname)
            t = time.time()
            matches, denied_dirs = _source_matches(rel, kind)
            if denied_dirs and not allow_tcc_gap:
                raise denied_dirs[0][1]
            if not dry_run and not staged and (matches or denied_dirs):
                os.makedirs(str(raw_root), exist_ok=True)
                os.makedirs(str(manifest_root), exist_ok=True)
                try:
                    os.mkdir(part)
                except FileExistsError:
                    sys.exit(f"Snapshot '{name}' is already being staged by another run ({part}).")
                staged = True
            if denied_dirs:
                for dpath, dexc in denied_dirs:
                    _record_permission_gap(permission_gaps, group, sname, key, dpath, kind, dexc)
                if not matches:
                    continue
            if kind in ("glob", "sqliteGlob", "teamupRunsWalk", "teamupBoardsWalk"):
                if not matches:
                    missing.append(f"{key}  (no file matches its patterns)")
                    continue
                if dry_run:
                    print(f"  [dry-run] {key}: {len(matches)} match(es)", flush=True)
                    work.append((dst, matches[0], kind, None))
                    continue
                os.makedirs(dst, exist_ok=True)
                is_sqlite = kind in ("sqliteGlob", "teamupBoardsWalk")
                copied_any = False
                for m in matches:
                    target = os.path.join(dst, os.path.relpath(m, HOME).replace(os.sep, "__"))
                    try:
                        if is_sqlite:
                            method = copy_sqlite(m, target)
                            work.append((target, m, "sqlite", method))
                        else:
                            _copy_tree_or_file(m, target, capture_stderr=allow_tcc_gap)
                            work.append((target, m, "tree" if os.path.isdir(m) else "file", None))
                        copied_any = True
                    except Exception as exc:
                        if allow_tcc_gap and is_permission_error(exc):
                            _remove_partial_target(target)
                            _record_permission_gap(permission_gaps, group, sname, key, m, kind, exc)
                            continue
                        raise
                if not copied_any:
                    _remove_partial_target(dst)
                    continue
            else:
                if not matches:
                    missing.append(f"{key}  ({rel})")
                    continue
                src = matches[0]
                if dry_run:
                    print(f"  [dry-run] {key}: {src}", flush=True)
                    work.append((dst, src, kind, None))
                    continue
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                try:
                    if kind == "sqlite":
                        method = copy_sqlite(src, dst)
                        work.append((dst, src, kind, method))
                    else:
                        _copy_tree_or_file(src, dst, capture_stderr=allow_tcc_gap)
                        work.append((dst, src, kind, None))
                except Exception as exc:
                    if allow_tcc_gap and is_permission_error(exc):
                        _remove_partial_target(dst)
                        _record_permission_gap(permission_gaps, group, sname, key, src, kind, exc)
                        continue
                    raise
            captured_sources.append(key)
            print(f"  copied {key}  ({time.time()-t:.1f}s)", flush=True)
        if dry_run:
            print(f"dry-run {name}: {len(work)} source(s) matched, {len(missing)} missing")
            if missing:
                print("NOT FOUND:", *missing, sep="\n  ")
            if skip_missing and not work:
                sys.exit(empty_status)
            if missing and not skip_missing:
                sys.exit(1)
            return
        if not work and not permission_gaps:
            if skip_missing:
                print("Nothing was copied. No snapshot written. Missing sources:", *missing, sep="\n  ")
                sys.exit(empty_status)
            sys.exit("Nothing was copied. No snapshot written.\nNot found:\n  " + "\n  ".join(missing))

        jobs = []
        for dst, src, kind, method in work:
            if os.path.isdir(dst) and not os.path.islink(dst):
                for d, _, fs in os.walk(dst):
                    for f in fs:
                        if f != ".DS_Store":
                            p = os.path.join(d, f)
                            jobs.append((p, os.path.join(src, os.path.relpath(p, dst)), kind, method))
            else:
                jobs.append((dst, src, kind, method))
        n = total = errors = changed = 0
        coverage_records = []
        with open(tmp_manifest, "w") as out:
            tmp_manifest_created = True
            if jobs:
                origin_of = {p: o for p, o, _, _ in jobs}
                with ProcessPoolExecutor(12) as ex:
                    for path, facts in ex.map(inspect, jobs, chunksize=64):
                        rel = os.path.relpath(path, part)
                        group, sname = rel.split(os.sep)[:2]
                        row = {"snapshot": name, "lakePath": os.path.join("raw", name, rel), "group": group, "source": sname,
                               "originPath": origin_of[path], **facts}
                        if "sqliteCoverage" in facts:
                            coverage_records.append({
                                "lakePath": row["lakePath"],
                                "originPath": row["originPath"],
                                "copiedWith": facts.get("copiedWith"),
                                **facts["sqliteCoverage"],
                            })
                        total += facts.get("bytes", 0)
                        errors += "error" in facts
                        changed += facts.get("matchesOrigin") is False
                        out.write(json.dumps(row, ensure_ascii=False) + "\n"); n += 1

        captured_at_utc = datetime.now(timezone.utc).isoformat(timespec="seconds")
        snapshot_manifest = {
            "snapshot": name,
            "capturedAtUtc": captured_at_utc,
            "filesManifest": f"files{name}.jsonl",
            "filesCount": n,
            "totalBytes": total,
            "errors": errors,
            "changed": changed,
            "permission_gaps": permission_gaps,
            "missing": missing,
            "capturedSources": captured_sources,
            "coverageStores": coverage_records,
        }
        snap_manifest_path = os.path.join(part, "manifest.json")
        with open(snap_manifest_path, "w") as smf:
            json.dump(snapshot_manifest, smf, indent=2, ensure_ascii=False)
            smf.write("\n")

        os.rename(tmp_manifest, manifest)
        manifest_published = True
        os.rename(part, final)
        published = True
    except BaseException:
        if not published:
            if staged and os.path.exists(part):
                _remove_partial_target(part)
            if manifest_published and os.path.exists(manifest):
                _remove_partial_target(manifest)
            if tmp_manifest_created and os.path.exists(tmp_manifest):
                _remove_partial_target(tmp_manifest)
        raise
    subprocess.run(["chmod", "-R", "a-w", final], check=True)
    os.chmod(manifest, 0o444)
    with open(os.path.join(LAKE, "manifest", "SHA256SUMS"), "a") as sums:
        sums.write(f"{sha_of(manifest)}  files{name}.jsonl\n")
    try:
        sys.path.insert(0, os.path.dirname(__file__))
        import verifyArchiveIntegrity as vai
        from pathlib import Path as _Path
        vai.append_seal_chain_entry(_Path(LAKE), name, captured_at_utc=captured_at_utc)
    except Exception as exc:
        print(f"  warning: archiveSealChain append failed: {exc}", file=sys.stderr, flush=True)
    if seal_uchg and sys.platform == "darwin":
        subprocess.run(["chflags", "-R", "uchg", final], check=True)
        subprocess.run(["chflags", "uchg", manifest], check=True)
    if coverage_records or permission_gaps:
        cov_path = os.path.join(LAKE, "manifest", f"coverage{name}.json")
        with open(cov_path, "w") as cf:
            json.dump({"snapshot": name, "capturedAtUtc": captured_at_utc,
                       "stores": coverage_records, "permission_gaps": permission_gaps},
                      cf, indent=2, ensure_ascii=False)
        os.chmod(cov_path, 0o444)
        print(f"coverage summary: {cov_path}")
        for rec in coverage_records:
            label = f"{rec.get('browser')}/{rec.get('profile')}" if rec.get("storeType") == "chromiumHistory" else rec.get("storeType")
            print(f"  [{label}] {rec.get('earliestUtc')} .. {rec.get('latestUtc')} ({rec.get('copiedWith')})")
    print(f"snapshot {name}: {n} files, {total/1e9:.2f} GB, {errors} errors, "
          f"{len(permission_gaps)} permission gaps, "
          f"{changed} files whose original changed while the snapshot ran")
    print(f"manifest: {manifest}")
    print(f"snapshot manifest: {os.path.join(final, 'manifest.json')}")
    if missing:
        print("NOT FOUND, not in this snapshot:", *missing, sep="\n  ")
    if errors:
        print(f"INSPECT ERRORS: {errors} file(s) failed hashing/inspection (see {manifest})")
    if errors or (missing and not skip_missing):
        sys.exit(1)


if __name__ == "__main__":
    main()
