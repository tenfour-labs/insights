"""Live read-only Skydive & Skysight Monitor API service for TenFour Insights.

Works immediately on a fresh installation even before `corpus.duckdb` exists.
Reads Skydive's live WAL SQLite databases strictly read-only (`mode=ro` + `PRAGMA query_only=ON`,
never using `immutable=1` on live WAL files), caches parsed snapshots keyed on `(db, wal)` stat
signatures, and preserves 100% of raw opaque `ciphertext` and source JSON bytes verbatim (`INV-06`).

Explicit three-tier consumer provenance labels:
  - `recorded_by_skydive`: task records, linked/unlinked history, and files in `primary.sqlite3`.
  - `observed_on_this_mac`: Skysight desktop events and `LocalInputStatistics` hourly metrics.
  - `captured_through_insights`: requests actually recorded by the 127.0.0.1 pass-through logger.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import plistlib
import re
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator
from urllib.parse import quote

DEFAULT_SKYDIVE_APP_SUPPORT = Path.home() / "Library" / "Application Support" / "com.openai.sky.dive"
DEFAULT_SKYDIVE_GROUP_DIR = Path.home() / "Library" / "Group Containers" / "2DC432GLL2.com.openai.sky.Skydive"
DEFAULT_CUA_GROUP_DIR = Path.home() / "Library" / "Group Containers" / "2DC432GLL2.com.openai.sky.CUAService"
DEFAULT_SKYSIGHT_SETTINGS = Path.home() / ".codex" / "skysight" / "settings.json"
DEFAULT_SKYDIVE_PREFS = Path.home() / "Library" / "Preferences" / "com.openai.sky.dive.plist"
DEFAULT_SKYDIVE_APP_PATH = Path.home() / ".codex" / "skydive" / "Skydive.app"
_ALT_SKYDIVE_APP_PATHS: tuple[Path, ...] = (
    Path("/Applications/Skydive.app"),
    Path.home() / "Applications" / "Skydive.app",
)
DEFAULT_LAKE_DIR = Path(os.environ.get("TF_LAKE_DIR") or (Path.home() / "data" / "aiCorpus" / "lake"))
SKYDIVE_BUNDLE_ID = "com.openai.sky.dive"
SKYDIVE_CAPTURE_SOURCES = (
    "macLive/skydiveTasks",
    "macLive/skydiveActivity.sqlite",
    "macTelemetry/skysightSegments",
    "macTelemetry/skydiveApprovals",
    "macTelemetry/skydiveAnalytics.sqlite",
    "macTelemetry/skysightSettings.json",
    "macTelemetry/skydivePreferences.plist",
)

_SAFE_ACCOUNT_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
_SAFE_RECORD_ID_RE = re.compile(r"^[A-Za-z0-9._:@/-]{1,256}$")
_SAFE_BUNDLE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{1,127}$")
_ALLOWED_CONTROL_ACTIONS = frozenset(
    {"focus", "launch", "restart", "stop", "open_accessibility", "open_screen_recording"}
)
_ALLOWED_LAUNCHER_INPUT = frozenset({"voiceWithEditor", "voice", "text"})
_ALLOWED_LAUNCHER_INPUT_MAP: dict[str, str] = {v.lower(): v for v in _ALLOWED_LAUNCHER_INPUT}
_ALLOWED_CURSOR_SPEED = frozenset({"slow", "normal", "fast"})

_RE_FREEZE_MIC = re.compile(
    r"\b(frozen|freeze|can you hear|hear me|restarting|restart|stuck|hung|unresponsive|are you there|not responding|crashed?)\b",
    re.IGNORECASE,
)
_RE_HANDS_OFF = re.compile(
    r"\b(let the user|hands[\s-]?off|do the clicking|provide guidance|i'?ll move|i will move|myself|stop clicking|don'?t click|do not click|over[\s-]?steer|instead of clicking)\b",
    re.IGNORECASE,
)
_RE_MULTI_AGENT = re.compile(
    r"\b(claude|antigravity|codex|herdr|wezterm|teamup|subagent|multi[\s-]?agent|terminal|panel|panels|dispatch|workspace|desktops?|corpus|insights|tenfour)\b",
    re.IGNORECASE,
)
_RE_OBS_AUDIO = re.compile(
    r"\b(obs|record(?:ing)?|audio|mic(?:rophone)?|kokoro|tts|voice|speak|speech|sound|video|blackhole|ffmpeg|launchagent|playback)\b",
    re.IGNORECASE,
)
_RE_WINDOW_LAYOUT = re.compile(
    r"\b(window|monitor|screen|arrange|tile|resize|move|split|left|right|focus|space|desktop|display|chrome|obsidian|finder|minim|close)\b",
    re.IGNORECASE,
)
_RE_SETTINGS_META = re.compile(
    r"\b(skydive|antinote|cloud|widget|bubble|overlay|timestamp|setting|permission|accessibility|cursor|speed|launcher|shortcut|icon|menu bar)\b",
    re.IGNORECASE,
)


def _atomic_write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    existing_mode: int | None = None
    try:
        existing_mode = path.stat().st_mode & 0o777
    except OSError:
        existing_mode = None
    payload = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        target_mode = existing_mode if existing_mode is not None else 0o600
        try:
            os.chmod(tmp_name, target_mode)
        except OSError:
            pass
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _parse_ts_safe(val: Any) -> float | None:
    """Parse an epoch int/float or ISO-8601 timestamp string safely without raising."""
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        f = float(val)
        if f != f or f in (float("inf"), float("-inf")):
            return None
        return f
    if isinstance(val, str):
        s = val.strip()
        if not s:
            return None
        try:
            f = float(s)
            if f != f or f in (float("inf"), float("-inf")):
                return None
            return f
        except ValueError:
            pass
        try:
            dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.timestamp()
        except ValueError:
            return None
    return None


def _decode_ciphertext_field(raw: Any) -> tuple[str, bytes, bool]:
    """Decode a TEXT or BLOB ciphertext value without repr corruption.

    Returns (display_text_or_b64, raw_bytes, is_base64_binary).
    """
    if raw is None:
        return "", b"", False
    if isinstance(raw, (bytes, bytearray, memoryview)):
        raw_b = bytes(raw)
        if not raw_b:
            return "", b"", False
        try:
            return raw_b.decode("utf-8"), raw_b, False
        except UnicodeDecodeError:
            return base64.b64encode(raw_b).decode("ascii"), raw_b, True
    s = str(raw)
    return s, s.encode("utf-8", "surrogatepass"), False


def _classify_task(task: dict[str, Any]) -> tuple[str, list[str], str]:
    """Classify a Skydive task into (theme, frictionFlags, visualTone)."""
    hay = f"{task.get('title') or ''} {task.get('request') or ''} {task.get('reason') or ''}"
    state = str(task.get("state") or "").lower()
    reason = str(task.get("reason") or "").strip().lower()
    hidden = bool(task.get("hidden", False))
    linked = int(task.get("linkedHistoryCount") or 0)
    cmds = int(task.get("commandCount") or 0)
    dur = task.get("durationSec")

    flags: list[str] = []
    if state == "paused" or reason == "paused":
        flags.append("paused")
    if _RE_FREEZE_MIC.search(hay):
        flags.append("freeze_or_mic")
    if _RE_HANDS_OFF.search(hay):
        flags.append("hands_off")
    if linked >= 200 or cmds >= 50 or (dur is not None and float(dur) >= 120.0):
        flags.append("heavy_run")

    if "freeze_or_mic" in flags:
        theme = "freeze_mic"
    elif "hands_off" in flags:
        theme = "hands_off"
    elif _RE_MULTI_AGENT.search(hay):
        theme = "multi_agent"
    elif _RE_OBS_AUDIO.search(hay):
        theme = "obs_audio"
    elif _RE_SETTINGS_META.search(hay):
        theme = "settings_meta"
    elif _RE_WINDOW_LAYOUT.search(hay):
        theme = "window_layout"
    else:
        theme = "general"

    # Visual color-block tone:
    # - butter (#FFD166): paused, freeze/mic checks, or hands-off corrections (review first)
    # - periwinkle (#8E9EFB): multi-agent & terminal orchestration workstreams
    # - coral (#DA7756): OBS/recording/audio & heavy high-command runs
    # - carbon (#222429 / #E4E6EB): quiet hidden micro-tasks with < 10 history items
    # - mint (#8DFFD9): smooth completed desktop tasks
    if "paused" in flags or "freeze_or_mic" in flags or "hands_off" in flags:
        tone = "butter"
    elif theme == "multi_agent":
        tone = "periwinkle"
    elif theme == "obs_audio" or "heavy_run" in flags:
        tone = "coral"
    elif hidden and linked < 10:
        tone = "carbon"
    else:
        tone = "mint"
    return theme, flags, tone


def _utc_iso(ts: float | int | None) -> str | None:
    if ts is None:
        return None
    try:
        return datetime.fromtimestamp(float(ts), tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (ValueError, OSError, OverflowError):
        return None


def _sha256_bytes(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _sha256_str(s: str) -> str:
    return _sha256_bytes(s.encode("utf-8", "surrogatepass"))


def _pid_alive(pid: int | None) -> bool:
    if not pid or pid <= 0:
        return False
    try:
        os.kill(int(pid), 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _stat_sig(path: Path) -> tuple[bool, int, int]:
    try:
        st = path.stat()
        return True, int(st.st_mtime_ns), int(st.st_size)
    except OSError:
        return False, 0, 0


def _sqlite_wal_sig(db_path: Path) -> tuple[Any, ...]:
    wal = Path(f"{db_path}-wal")
    shm = Path(f"{db_path}-shm")
    return (_stat_sig(db_path), _stat_sig(wal), _stat_sig(shm))


def _open_live_sqlite_ro(db_path: Path) -> sqlite3.Connection:
    encoded = quote(str(db_path), safe="/:")
    con = sqlite3.connect(f"file:{encoded}?mode=ro", uri=True, timeout=3.0)
    con.execute("PRAGMA query_only = ON")
    con.execute("PRAGMA busy_timeout = 2000")
    return con


def _table_exists(con: sqlite3.Connection, name: str) -> bool:
    return con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def _read_json_safe(path: Path) -> tuple[Any, str | None]:
    if not path.is_file():
        return None, None
    try:
        raw = path.read_text(encoding="utf-8", errors="replace")
        return json.loads(raw), None
    except PermissionError as exc:
        return None, f"permission_denied: {exc}"
    except (OSError, json.JSONDecodeError) as exc:
        return None, f"read_error: {exc}"


class SkydiveMonitorService:
    """Thread-safe, read-only live monitor for Skydive + Skysight + local pass-through coverage."""

    def __init__(
        self,
        *,
        app_support_dir: Path | None = None,
        skydive_group_dir: Path | None = None,
        cua_group_dir: Path | None = None,
        skysight_settings_path: Path | None = None,
        prefs_path: Path | None = None,
        skydive_app_path: Path | None = None,
        lake_dir: Path | None = None,
        passthrough_status_fn: Callable[[], dict[str, Any]] | None = None,
        command_runner: Callable[[list[str]], tuple[int, str, str]] | None = None,
    ) -> None:
        env_support = os.environ.get("TF_SKYDIVE_APP_SUPPORT")
        self.app_support_dir = Path(app_support_dir or (Path(env_support) if env_support else DEFAULT_SKYDIVE_APP_SUPPORT))
        self.skydive_group_dir = Path(skydive_group_dir or DEFAULT_SKYDIVE_GROUP_DIR)
        self.cua_group_dir = Path(cua_group_dir or DEFAULT_CUA_GROUP_DIR)
        self.skysight_settings_path = Path(skysight_settings_path or DEFAULT_SKYSIGHT_SETTINGS)
        self.prefs_path = Path(prefs_path or DEFAULT_SKYDIVE_PREFS)
        self.skydive_app_path = Path(skydive_app_path or DEFAULT_SKYDIVE_APP_PATH)
        self.lake_dir = Path(lake_dir or DEFAULT_LAKE_DIR)
        self._passthrough_status_fn = passthrough_status_fn
        self._command_runner = command_runner

        self._lock = threading.Lock()
        self._config_write_lock = threading.Lock()
        self._db_parse_lock = threading.Lock()
        self._db_cache: dict[str, tuple[tuple[Any, ...], dict[str, Any]]] = {}
        self._exposure_cache: tuple[tuple[Any, ...], dict[str, Any]] | None = None

    def _resolve_skydive_app_path(self) -> Path | None:
        if self.skydive_app_path.exists():
            return self.skydive_app_path
        if self.skydive_app_path == DEFAULT_SKYDIVE_APP_PATH:
            for alt in _ALT_SKYDIVE_APP_PATHS:
                if alt.exists():
                    return alt
        return None

    def _run_argv(
        self,
        argv: list[str],
        *,
        timeout_s: float = 15.0,
        env: dict[str, str] | None = None,
    ) -> tuple[int, str, str]:
        if self._command_runner is not None:
            return self._command_runner(list(argv))
        proc = subprocess.run(
            argv,
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
        return int(proc.returncode), proc.stdout or "", proc.stderr or ""

    # ------------------------------------------------------------------ discovery

    def _discover_accounts(self) -> list[dict[str, Any]]:
        tasks_dir = self.app_support_dir / "Tasks"
        accounts: list[dict[str, Any]] = []
        if not tasks_dir.is_dir():
            return accounts
        try:
            children = sorted(tasks_dir.iterdir())
        except OSError:
            return accounts
        for child in children:
            if not child.is_dir():
                continue
            db_path = child / "primary.sqlite3"
            if db_path.is_file():
                st = db_path.stat()
                accounts.append(
                    {
                        "accountId": child.name,
                        "shortId": child.name[:10],
                        "dbPath": str(db_path),
                        "bytes": int(st.st_size),
                        "mtimeUtc": _utc_iso(st.st_mtime),
                    }
                )
        accounts.sort(key=lambda a: a["mtimeUtc"] or "", reverse=True)
        return accounts

    def _resolve_account_db(self, account: str | None) -> tuple[str | None, Path | None, list[dict[str, Any]]]:
        accounts = self._discover_accounts()
        if not accounts:
            return None, None, accounts
        if account:
            clean = account.strip()
            if not _SAFE_ACCOUNT_RE.fullmatch(clean):
                raise ValueError(f"Invalid account id: {account!r}")
            for a in accounts:
                if a["accountId"] == clean or a["shortId"] == clean:
                    return a["accountId"], Path(a["dbPath"]), accounts
            raise ValueError(f"Unknown Skydive account: {clean}")
        first = accounts[0]
        return first["accountId"], Path(first["dbPath"]), accounts

    # ------------------------------------------------------------------ DB snapshot cache

    def _load_db_snapshot(self, account_id: str, db_path: Path) -> dict[str, Any]:
        sig = _sqlite_wal_sig(db_path)
        with self._lock:
            cached = self._db_cache.get(account_id)
            if cached is not None and cached[0] == sig:
                return cached[1]

        with self._db_parse_lock:
            sig_now = _sqlite_wal_sig(db_path)
            with self._lock:
                cached = self._db_cache.get(account_id)
                if cached is not None and cached[0] == sig_now:
                    return cached[1]
            snap = self._parse_primary_db(account_id, db_path)
            with self._lock:
                self._db_cache[account_id] = (sig_now, snap)
            return snap

    def _parse_primary_db(self, account_id: str, db_path: Path) -> dict[str, Any]:
        con = _open_live_sqlite_ro(db_path)
        now_ts = time.time()
        tasks_by_id: dict[int, dict[str, Any]] = {}
        history_by_id: dict[str, dict[str, Any]] = {}
        history_order: list[str] = []
        task_to_history: dict[int, list[str]] = defaultdict(list)
        unlinked_history: list[str] = []
        files_by_id: dict[str, dict[str, Any]] = {}
        task_to_files: dict[int, list[str]] = defaultdict(list)
        session_info: dict[str, Any] = {}
        state_info: dict[str, Any] = {}
        rtc_info: dict[str, Any] = {"active": False}
        table_counts: dict[str, int] = {}

        try:
            for tbl in ("tasks", "history_items", "files", "file_task_refs", "file_item_refs", "history_blobs", "pending"):
                if _table_exists(con, tbl):
                    table_counts[tbl] = int(con.execute(f'SELECT COUNT(*) FROM "{tbl}"').fetchone()[0])

            # history_session
            if _table_exists(con, "history_session"):
                row = con.execute(
                    "SELECT number, id, confirmed, activity, writer_pid, writer_process FROM history_session LIMIT 1"
                ).fetchone()
                if row:
                    pid = int(row[4]) if row[4] is not None else None
                    act_ts = _parse_ts_safe(row[3])
                    session_info = {
                        "number": int(row[0] or 0),
                        "sessionId": row[1],
                        "confirmed": bool(row[2]),
                        "activityTs": act_ts,
                        "activityUtc": _utc_iso(act_ts),
                        "ageSeconds": round(max(0.0, now_ts - act_ts), 1) if act_ts else None,
                        "writerPid": pid,
                        "writerAlive": _pid_alive(pid),
                        "writerProcess": row[5],
                    }

            # state
            if _table_exists(con, "state"):
                row = con.execute(
                    "SELECT revision, last_update_id, writer_epoch, next_task_id FROM state LIMIT 1"
                ).fetchone()
                if row:
                    state_info = {
                        "revision": int(row[0] or 0),
                        "lastUpdateId": row[1],
                        "writerEpoch": row[2],
                        "nextTaskId": int(row[3] or 0),
                    }

            # rtc_reservation
            if _table_exists(con, "rtc_reservation"):
                row = con.execute("SELECT id, pid, encrypted FROM rtc_reservation LIMIT 1").fetchone()
                if row and (row[0] or row[1] or row[2]):
                    r_pid = int(row[1]) if row[1] is not None else None
                    enc = bytes(row[2]) if isinstance(row[2], (bytes, bytearray)) else b""
                    rtc_info = {
                        "active": bool(row[0]) and _pid_alive(r_pid),
                        "reservationId": row[0],
                        "pid": r_pid,
                        "pidAlive": _pid_alive(r_pid),
                        "encryptedBytes": len(enc),
                        "encryptedSha256": _sha256_bytes(enc) if enc else None,
                    }

            # file refs
            file_task_map: dict[str, list[int]] = defaultdict(list)
            if _table_exists(con, "file_task_refs"):
                for fid, tid in con.execute("SELECT file_id, task_id FROM file_task_refs"):
                    file_task_map[str(fid)].append(int(tid))
                    task_to_files[int(tid)].append(str(fid))

            file_item_map: dict[str, list[str]] = defaultdict(list)
            if _table_exists(con, "file_item_refs"):
                for fid, iid in con.execute("SELECT file_id, item_id FROM file_item_refs"):
                    file_item_map[str(fid)].append(str(iid))

            # files
            unreferenced_files = 0
            if _table_exists(con, "files"):
                for fid, owner_tid, rev, ctxt, wb in con.execute(
                    "SELECT id, owner_task_id, revision, ciphertext, wire_bytes FROM files ORDER BY id"
                ):
                    fid_s = str(fid)
                    c_str, c_raw_bytes, c_is_b64 = _decode_ciphertext_field(ctxt)
                    t_refs = sorted(set(file_task_map.get(fid_s, [])))
                    i_refs = sorted(set(file_item_map.get(fid_s, [])))
                    if not t_refs and not i_refs:
                        unreferenced_files += 1
                    file_entry: dict[str, Any] = {
                        "id": fid_s,
                        "ownerTaskId": owner_tid,
                        "revision": int(rev or 0),
                        "wireBytes": int(wb or 0),
                        "taskRefs": t_refs,
                        "itemRefs": i_refs,
                        "ciphertextChars": len(c_str),
                        "ciphertextBytes": len(c_raw_bytes),
                        "ciphertextSha256": _sha256_bytes(c_raw_bytes) if c_raw_bytes else None,
                        "locator": f"files/id={fid_s}/revision={rev}/ciphertext",
                    }
                    if c_is_b64:
                        file_entry["ciphertextEncoding"] = "base64"
                    files_by_id[fid_s] = file_entry

            # tasks
            hidden_count = 0
            visible_count = 0
            source_counts: Counter[str] = Counter()
            state_counts: Counter[str] = Counter()
            earliest_task_created: float | None = None
            latest_task_created: float | None = None

            if _table_exists(con, "tasks"):
                for tid, raw_rec, wb in con.execute("SELECT id, record, wire_bytes FROM tasks ORDER BY id DESC"):
                    raw_bytes = raw_rec if isinstance(raw_rec, (bytes, bytearray)) else str(raw_rec).encode("utf-8")
                    raw_sha = _sha256_bytes(bytes(raw_bytes))
                    try:
                        obj = json.loads(bytes(raw_bytes).decode("utf-8", "replace"))
                    except json.JSONDecodeError:
                        obj = {}
                    if not isinstance(obj, dict):
                        obj = {}
                    hidden = bool(obj.get("hidden", False))
                    source = str(obj.get("source") or "unknown")
                    state = str(obj.get("state") or "unknown")
                    created = _parse_ts_safe(obj.get("created"))
                    activated = _parse_ts_safe(obj.get("activated"))
                    deactivated = _parse_ts_safe(obj.get("deactivated"))
                    changed = _parse_ts_safe(obj.get("changed"))
                    last_accessed = _parse_ts_safe(obj.get("last_accessed"))
                    duration_sec = (
                        round(max(0.0, deactivated - activated), 2)
                        if activated is not None and deactivated is not None
                        else None
                    )
                    if hidden:
                        hidden_count += 1
                    else:
                        visible_count += 1
                    source_counts[source] += 1
                    state_counts[state] += 1
                    if created is not None:
                        if earliest_task_created is None or created < earliest_task_created:
                            earliest_task_created = created
                        if latest_task_created is None or created > latest_task_created:
                            latest_task_created = created

                    tasks_by_id[int(tid)] = {
                        "id": int(tid),
                        "title": str(obj.get("title") or ""),
                        "request": str(obj.get("request") or ""),
                        "source": source,
                        "state": state,
                        "hidden": hidden,
                        "reason": str(obj.get("reason") or ""),
                        "created": created,
                        "createdUtc": _utc_iso(created),
                        "activatedUtc": _utc_iso(activated),
                        "deactivatedUtc": _utc_iso(deactivated),
                        "changedUtc": _utc_iso(changed),
                        "lastAccessedUtc": _utc_iso(last_accessed),
                        "durationSec": duration_sec,
                        "wireBytes": int(wb or 0),
                        "rawSha256": raw_sha,
                        "locator": f"tasks/id={tid}/record",
                        "provenance": "recorded_by_skydive",
                    }

            # history_items (lightweight metadata index in memory; verbatim ciphertext fetched directly on detail)
            kind_counts: Counter[str] = Counter()
            sealed_count = 0
            plaintext_count = 0
            multi_task_count = 0
            total_task_links = 0
            earliest_expires: float | None = None
            expiring_24h = 0
            expiring_72h = 0
            expired_already = 0
            retention_buckets: Counter[str] = Counter()
            task_kind_counts: dict[int, Counter[str]] = defaultdict(Counter)
            task_earliest_exp: dict[int, float] = {}

            if _table_exists(con, "history_items"):
                for hid, kind, created, expires_at, rev, raw_rec in con.execute(
                    "SELECT id, kind, created, expires_at, revision, record FROM history_items ORDER BY created DESC, id DESC"
                ):
                    hid_s = str(hid)
                    raw_bytes = raw_rec if isinstance(raw_rec, (bytes, bytearray)) else str(raw_rec).encode("utf-8")
                    raw_sha = _sha256_bytes(bytes(raw_bytes))
                    try:
                        obj = json.loads(bytes(raw_bytes).decode("utf-8", "replace"))
                    except json.JSONDecodeError:
                        obj = {}
                    if not isinstance(obj, dict):
                        obj = {}
                    raw_task_ids = obj.get("task_ids")
                    t_ids = [
                        int(x)
                        for x in (raw_task_ids if isinstance(raw_task_ids, list) else [])
                        if (isinstance(x, int) and not isinstance(x, bool)) or (isinstance(x, str) and x.isdigit())
                    ]
                    ctxt = obj.get("ciphertext")
                    plain_text = obj.get("text")
                    plain_str = str(plain_text) if plain_text is not None else None
                    has_cipher = isinstance(ctxt, str) and len(ctxt) > 0
                    c_bytes = len(ctxt.encode("utf-8", "surrogatepass")) if has_cipher else 0
                    c_sha = _sha256_str(ctxt) if has_cipher else None

                    kind_s = str(kind)
                    kind_counts[kind_s] += 1
                    if has_cipher:
                        sealed_count += 1
                    else:
                        plaintext_count += 1

                    c_f = _parse_ts_safe(created)
                    e_f = _parse_ts_safe(expires_at)
                    ttl_h = round((e_f - c_f) / 3600.0, 1) if (c_f is not None and e_f is not None) else None
                    if ttl_h is not None:
                        if ttl_h <= 170:
                            retention_buckets["7d"] += 1
                        elif ttl_h <= 740:
                            retention_buckets["30d"] += 1
                        else:
                            retention_buckets["other"] += 1

                    if e_f is not None:
                        if earliest_expires is None or e_f < earliest_expires:
                            earliest_expires = e_f
                        rem_h = (e_f - now_ts) / 3600.0
                        if rem_h <= 0:
                            expired_already += 1
                        elif rem_h <= 24.0:
                            expiring_24h += 1
                        if 0 < rem_h <= 72.0:
                            expiring_72h += 1

                    if not t_ids:
                        unlinked_history.append(hid_s)
                    else:
                        total_task_links += len(t_ids)
                        if len(t_ids) > 1:
                            multi_task_count += 1
                        for tid in t_ids:
                            task_to_history[tid].append(hid_s)
                            task_kind_counts[tid][kind_s] += 1
                            if e_f is not None and (tid not in task_earliest_exp or e_f < task_earliest_exp[tid]):
                                task_earliest_exp[tid] = e_f

                    history_order.append(hid_s)
                    history_by_id[hid_s] = {
                        "id": hid_s,
                        "kind": kind_s,
                        "created": c_f,
                        "createdUtc": _utc_iso(c_f),
                        "expiresAt": e_f,
                        "expiresUtc": _utc_iso(e_f),
                        "ttlHours": ttl_h,
                        "revision": int(rev or 0),
                        "taskIds": t_ids,
                        "sealed": has_cipher,
                        "textPreview": plain_str[:240] if plain_str is not None else None,
                        "textTruncated": bool(plain_str is not None and len(plain_str) > 240),
                        "textFullChars": len(plain_str) if plain_str is not None else 0,
                        "ciphertextBytes": c_bytes,
                        "ciphertextSha256": c_sha,
                        "rawSha256": raw_sha,
                        "locator": (
                            f"history_items/id={hid_s}/revision={rev}/record#/ciphertext"
                            if has_cipher
                            else f"history_items/id={hid_s}/revision={rev}/record"
                        ),
                        "provenance": "recorded_by_skydive",
                    }

            # Ensure true chronological ordering even if a DB mixes numeric epochs and ISO-8601 strings
            history_order.sort(key=lambda hid: (history_by_id[hid].get("created") or -1.0, hid), reverse=True)
            unlinked_history.sort(key=lambda hid: (history_by_id[hid].get("created") or -1.0, hid), reverse=True)
            for tid in task_to_history:
                task_to_history[tid].sort(key=lambda hid: (history_by_id[hid].get("created") or -1.0, hid), reverse=True)

            # Attach per-task summary metrics + intent theme / friction / visual tone
            theme_counts: Counter[str] = Counter()
            tone_counts: Counter[str] = Counter()
            friction_count = 0
            paused_count = 0
            heavy_count = 0
            for tid, t_obj in tasks_by_id.items():
                kc = task_kind_counts.get(tid, Counter())
                t_obj["linkedHistoryCount"] = len(task_to_history.get(tid, ()))
                t_obj["reasoningCount"] = int(kc.get("reasoning", 0))
                t_obj["commandCount"] = int(kc.get("command", 0))
                t_obj["commandResultCount"] = int(kc.get("command_result", 0))
                t_obj["userTextCount"] = int(kc.get("user_text", 0))
                t_obj["fileCount"] = len(set(task_to_files.get(tid, ())))
                t_obj["earliestExpiresUtc"] = _utc_iso(task_earliest_exp.get(tid))
                theme, flags, tone = _classify_task(t_obj)
                t_obj["theme"] = theme
                t_obj["frictionFlags"] = flags
                t_obj["hasFriction"] = bool(flags)
                t_obj["tone"] = tone
                theme_counts[theme] += 1
                tone_counts[tone] += 1
                if flags:
                    friction_count += 1
                if "paused" in flags:
                    paused_count += 1
                if "heavy_run" in flags:
                    heavy_count += 1
        finally:
            con.close()

        return {
            "accountId": account_id,
            "dbPath": str(db_path),
            "parsedAtTs": now_ts,
            "tasksById": tasks_by_id,
            "taskIdsSorted": sorted(tasks_by_id.keys(), reverse=True),
            "historyById": history_by_id,
            "historyOrder": history_order,
            "taskToHistory": dict(task_to_history),
            "unlinkedHistory": unlinked_history,
            "filesById": files_by_id,
            "taskToFiles": {k: sorted(set(v)) for k, v in task_to_files.items()},
            "session": session_info,
            "state": state_info,
            "rtc": rtc_info,
            "tableCounts": table_counts,
            "summary": {
                "tasksTotal": len(tasks_by_id),
                "tasksHidden": hidden_count,
                "tasksVisible": visible_count,
                "tasksHiddenPct": round((hidden_count / len(tasks_by_id)) * 100.0, 1) if tasks_by_id else 0.0,
                "tasksBySource": dict(source_counts),
                "tasksByState": dict(state_counts),
                "tasksByTheme": dict(theme_counts),
                "tasksByTone": dict(tone_counts),
                "tasksWithFriction": friction_count,
                "tasksPaused": paused_count,
                "tasksHeavy": heavy_count,
                "earliestTaskCreated": earliest_task_created,
                "earliestTaskUtc": _utc_iso(earliest_task_created),
                "latestTaskCreated": latest_task_created,
                "latestTaskUtc": _utc_iso(latest_task_created),
                "historyTotal": len(history_by_id),
                "historyByKind": dict(kind_counts),
                "historySealed": sealed_count,
                "historyPlaintext": plaintext_count,
                "historyLinked": len(history_by_id) - len(unlinked_history),
                "historyUnlinked": len(unlinked_history),
                "historyMultiTask": multi_task_count,
                "historyTaskLinks": total_task_links,
                "tasksWithLinkedHistory": len(task_to_history),
                "filesTotal": len(files_by_id),
                "filesUnreferenced": unreferenced_files,
                "earliestExpiresAt": earliest_expires,
                "earliestExpiresUtc": _utc_iso(earliest_expires),
                "earliestHoursRemaining": round((earliest_expires - now_ts) / 3600.0, 1) if earliest_expires else None,
                "expiringWithin24h": expiring_24h,
                "expiringWithin72h": expiring_72h,
                "expiredAlready": expired_already,
                "retentionBuckets": dict(retention_buckets),
            },
        }

    # ------------------------------------------------------------------ backup status

    def _compute_backup_status(self) -> dict[str, Any]:
        raw_dir = self.lake_dir / "raw"
        chain_path = self.lake_dir / "manifest" / "archiveSealChain.jsonl"
        sealed_snaps: set[str] = set()
        if chain_path.is_file():
            try:
                for line in chain_path.read_text(encoding="utf-8", errors="replace").splitlines():
                    if not line.strip():
                        continue
                    rec = json.loads(line)
                    if isinstance(rec, dict) and rec.get("snapshot"):
                        sealed_snaps.add(str(rec["snapshot"]))
            except (OSError, json.JSONDecodeError):
                pass

        latest_snap: dict[str, Any] | None = None
        if raw_dir.is_dir():
            for snap_dir in sorted(raw_dir.iterdir(), reverse=True):
                if not snap_dir.is_dir() or snap_dir.name.endswith(".partial"):
                    continue
                skydive_dir = snap_dir / "macLive" / "skydiveTasks"
                if not skydive_dir.is_dir():
                    continue
                md_path = snap_dir / "manifest.json"
                md, _ = _read_json_safe(md_path)
                md = md if isinstance(md, dict) else {}
                has_skysight = (snap_dir / "macTelemetry" / "skysightSegments").is_dir()
                has_approvals = (snap_dir / "macTelemetry" / "skydiveApprovals").is_dir()
                latest_snap = {
                    "snapshot": snap_dir.name,
                    "capturedAtUtc": md.get("capturedAtUtc") or _utc_iso(snap_dir.stat().st_mtime),
                    "errors": int(md.get("errors") or 0),
                    "verifiedInSealChain": snap_dir.name in sealed_snaps,
                    "coversTasksDb": True,
                    "coversSkysight": has_skysight,
                    "coversApprovals": has_approvals,
                }
                break

        return {
            "backedUp": latest_snap is not None and latest_snap["errors"] == 0,
            "latestSnapshot": latest_snap,
            "recommendedCommand": "v2/bin/dailyCapture.sh",
            "lakeDir": str(self.lake_dir),
        }

    # ------------------------------------------------------------------ exposure (permissions + Skysight + local stats)

    def _exposure_sig(self) -> tuple[Any, ...]:
        soft_dir = self.cua_group_dir / "Library" / "Application Support" / "Software"
        seg_root = self.cua_group_dir / "Library" / "Caches" / "ComputerUse" / "Skysight" / "segments"
        act_db = self.skydive_group_dir / "Library" / "Application Support" / "LocalInputStatistics" / "activity.sqlite3"
        seg_count = 0
        newest_seg_sig: tuple[Any, ...] = (False, 0, 0)
        if seg_root.is_dir():
            try:
                segs = sorted(p for p in seg_root.iterdir() if p.is_dir() and not p.name.startswith("."))
                seg_count = len(segs)
                if segs:
                    newest_seg_sig = (
                        segs[-1].name,
                        _stat_sig(segs[-1] / "events.jsonl"),
                        _stat_sig(segs[-1] / "metadata.json"),
                    )
            except OSError:
                pass
        return (
            _stat_sig(soft_dir / "ComputerUseAppApprovals.json"),
            _stat_sig(soft_dir / "MessagesReadDecisions.json"),
            _stat_sig(soft_dir / "MessagesSendApprovals.json"),
            _stat_sig(self.skysight_settings_path),
            _stat_sig(self.prefs_path),
            _sqlite_wal_sig(act_db),
            seg_count,
            newest_seg_sig,
        )

    def get_exposure(self, *, earliest_skydive_task_ts: float | None = None) -> dict[str, Any]:
        earliest_key = round(float(earliest_skydive_task_ts), 3) if earliest_skydive_task_ts is not None else None
        cache_key = (self._exposure_sig(), earliest_key)
        with self._lock:
            if self._exposure_cache is not None and self._exposure_cache[0] == cache_key:
                return self._exposure_cache[1]

        soft_dir = self.cua_group_dir / "Library" / "Application Support" / "Software"
        app_approvals, app_err = _read_json_safe(soft_dir / "ComputerUseAppApprovals.json")
        msg_read, msg_read_err = _read_json_safe(soft_dir / "MessagesReadDecisions.json")
        msg_send, msg_send_err = _read_json_safe(soft_dir / "MessagesSendApprovals.json")
        skysight_settings, settings_err = _read_json_safe(self.skysight_settings_path)

        approved_bundles: list[str] = []
        if isinstance(app_approvals, dict) and isinstance(app_approvals.get("approvedBundleIdentifiers"), list):
            approved_bundles = [str(x) for x in app_approvals["approvedBundleIdentifiers"] if x]
        approved_set = set(approved_bundles)

        # Preferences plist (com.openai.sky.dive.plist)
        prefs_summary: dict[str, Any] = {}
        prefs_err: str | None = None
        if self.prefs_path.is_file():
            try:
                pl = plistlib.loads(self.prefs_path.read_bytes())
                prefs_summary = {
                    "launcherInput": pl.get("skydive.launcherInput"),
                    "cursorSpeed": pl.get("skydive.cursorSpeed"),
                    "nativeMic": pl.get("skydive.nativeMic"),
                    "onboardingStep": pl.get("skydive.onboardingStep"),
                    "registeredAgentBundle": pl.get("registeredAgentBundle"),
                    "launcherHistory": list(pl.get("skydive.launcherHistory") or [])[:20],
                }
            except Exception as exc:
                prefs_err = str(exc)

        # LocalInputStatistics/activity.sqlite3
        hourly_rows: list[dict[str, Any]] = []
        metric_totals: dict[str, float] = {}
        act_db = self.skydive_group_dir / "Library" / "Application Support" / "LocalInputStatistics" / "activity.sqlite3"
        if act_db.is_file():
            try:
                c2 = _open_live_sqlite_ro(act_db)
                try:
                    by_hour: dict[str, dict[str, float]] = defaultdict(dict)
                    for lh, metric, total in c2.execute("SELECT local_hour, metric, total FROM activity ORDER BY local_hour"):
                        val = float(total or 0.0)
                        by_hour[str(lh)][str(metric)] = round(val, 2)
                        metric_totals[str(metric)] = round(metric_totals.get(str(metric), 0.0) + val, 2)
                    for lh in sorted(by_hour.keys()):
                        hourly_rows.append({"localHour": lh, "metrics": by_hour[lh]})
                finally:
                    c2.close()
            except sqlite3.Error:
                pass

        # Skysight segments
        seg_root = self.cua_group_dir / "Library" / "Caches" / "ComputerUse" / "Skysight" / "segments"
        total_events = 0
        total_suppressed = 0
        total_bytes = 0
        segments_count = 0
        events_predating_skydive = 0
        kind_counts: Counter[str] = Counter()
        app_stats: dict[str, dict[str, Any]] = {}
        recent_events: list[dict[str, Any]] = []
        oldest_seg: str | None = None
        newest_seg: str | None = None

        if seg_root.is_dir():
            try:
                segs = sorted(p for p in seg_root.iterdir() if p.is_dir() and not p.name.startswith("."))
            except OSError:
                segs = []
            segments_count = len(segs)
            if segs:
                oldest_seg = segs[0].name
                newest_seg = segs[-1].name
            for seg in segs:
                md, _ = _read_json_safe(seg / "metadata.json")
                if isinstance(md, dict):
                    total_suppressed += int(md.get("suppressedEventCount") or 0)
                ev_path = seg / "events.jsonl"
                if not ev_path.is_file():
                    continue
                try:
                    total_bytes += int(ev_path.stat().st_size)
                except OSError:
                    pass
                is_recent_seg = seg in segs[-3:]
                try:
                    with ev_path.open("rb") as fh:
                        line_no = 0
                        while True:
                            offset = fh.tell()
                            raw = fh.readline()
                            if not raw:
                                break
                            line_no += 1
                            s = raw.strip()
                            if not s:
                                continue
                            total_events += 1
                            try:
                                obj = json.loads(s.decode("utf-8", "replace"))
                            except json.JSONDecodeError:
                                continue
                            if not isinstance(obj, dict):
                                continue
                            ev_kind = str(obj.get("kind") or "unknown")
                            kind_counts[ev_kind] += 1
                            ts_str = str(obj.get("timestamp") or "")
                            if earliest_skydive_task_ts and ts_str:
                                try:
                                    ev_ts = datetime.fromisoformat(ts_str.replace("Z", "+00:00")).timestamp()
                                    if ev_ts < earliest_skydive_task_ts:
                                        events_predating_skydive += 1
                                except ValueError:
                                    pass
                            app = obj.get("app") if isinstance(obj.get("app"), dict) else {}
                            bid = str(app.get("bundleIdentifier") or "")
                            aname = str(app.get("name") or bid or "Unknown")
                            if bid or aname:
                                key = bid or aname
                                rec = app_stats.get(key)
                                if rec is None:
                                    rec = {
                                        "bundleId": bid,
                                        "name": aname,
                                        "events": 0,
                                        "approvedForControl": bid in approved_set if bid else False,
                                        "lastSeenUtc": ts_str or None,
                                        "kinds": Counter(),
                                    }
                                    app_stats[key] = rec
                                rec["events"] += 1
                                rec["kinds"][ev_kind] += 1
                                if ts_str and (not rec["lastSeenUtc"] or ts_str > rec["lastSeenUtc"]):
                                    rec["lastSeenUtc"] = ts_str

                            if is_recent_seg:
                                win = obj.get("window") if isinstance(obj.get("window"), dict) else {}
                                mouse = obj.get("mouse") if isinstance(obj.get("mouse"), dict) else {}
                                target = mouse.get("target") if isinstance(mouse.get("target"), dict) else {}
                                recent_events.append(
                                    {
                                        "recordId": f"{seg.name}:{line_no}",
                                        "segmentId": seg.name,
                                        "lineNo": line_no,
                                        "byteOffset": offset,
                                        "timestampUtc": ts_str or None,
                                        "kind": ev_kind,
                                        "appName": aname,
                                        "bundleId": bid,
                                        "approvedForControl": bid in approved_set if bid else False,
                                        "windowTitle": str(win.get("title") or "")[:120],
                                        "url": str(win.get("url") or "")[:180],
                                        "targetSummary": str(target.get("description") or target.get("role") or "")[:120],
                                        "provenance": "observed_on_this_mac",
                                    }
                                )
                except OSError:
                    continue

        obs_cfg = skysight_settings.get("observation") if isinstance(skysight_settings, dict) else {}
        if not isinstance(obs_cfg, dict):
            obs_cfg = {}
        raw_blocklist = obs_cfg.get("blocklist") or []
        blocked_bundles: set[str] = set()
        for entry in raw_blocklist:
            if isinstance(entry, str) and entry.strip():
                blocked_bundles.add(entry.strip())
            elif isinstance(entry, dict):
                bid_val = entry.get("bundleID") or entry.get("bundleIdentifier") or entry.get("bundleId")
                if isinstance(bid_val, str) and bid_val.strip():
                    blocked_bundles.add(bid_val.strip())

        observed_apps = sorted(
            [
                {
                    "bundleId": r["bundleId"],
                    "name": r["name"],
                    "events": r["events"],
                    "approvedForControl": r["approvedForControl"],
                    "blockedInSkysight": bool(r["bundleId"] and r["bundleId"] in blocked_bundles),
                    "lastSeenUtc": r["lastSeenUtc"],
                    "topKind": r["kinds"].most_common(1)[0][0] if r["kinds"] else "",
                }
                for r in app_stats.values()
            ],
            key=lambda x: x["events"],
            reverse=True,
        )
        observed_bundles = {r["bundleId"] for r in observed_apps if r["bundleId"]}
        approved_apps_list = [
            {
                "bundleId": bid,
                "observedInSkysight": bid in observed_bundles,
                "observedEvents": next((r["events"] for r in observed_apps if r["bundleId"] == bid), 0),
                "blockedInSkysight": bid in blocked_bundles,
                "displayName": next((r["name"] for r in observed_apps if r["bundleId"] == bid), bid.split(".")[-1]),
            }
            for bid in approved_bundles
        ]

        recent_events.sort(key=lambda e: (e["timestampUtc"] or "", e["lineNo"]), reverse=True)

        result = {
            "ok": True,
            "provenanceNote": (
                "Skysight observes desktop activity across apps on this Mac. "
                "A desktop click observed during a Skydive task does not prove Skydive clicked it."
            ),
            "permissions": {
                "approvedAppsCount": len(approved_bundles),
                "approvedApps": approved_apps_list,
                "messagesRead": msg_read if isinstance(msg_read, dict) else {},
                "messagesSend": msg_send if isinstance(msg_send, dict) else {},
                "messagesReadAllowAll": isinstance(msg_read, dict) and msg_read.get("readAccessPolicy") == "allowAllChats",
                "messagesSendAllowAll": isinstance(msg_send, dict) and bool(msg_send.get("allowAllChats")),
                "observationRules": {
                    "defaultApplicationBehavior": obs_cfg.get("defaultApplicationBehavior"),
                    "defaultURLBehavior": obs_cfg.get("defaultURLBehavior"),
                    "allowlist": obs_cfg.get("allowlist") or [],
                    "blocklist": obs_cfg.get("blocklist") or [],
                },
                "preferences": prefs_summary,
                "errors": [e for e in (app_err, msg_read_err, msg_send_err, settings_err, prefs_err) if e],
            },
            "skysight": {
                "segmentsCount": segments_count,
                "oldestSegment": oldest_seg,
                "newestSegment": newest_seg,
                "totalEvents": total_events,
                "suppressedEvents": total_suppressed,
                "totalBytes": total_bytes,
                "eventsPredatingFirstSkydiveTask": events_predating_skydive,
                "byKind": dict(kind_counts.most_common(20)),
                "observedAppsCount": len(observed_apps),
                "observedAndApprovedCount": sum(1 for r in observed_apps if r["approvedForControl"]),
                "observedApps": observed_apps[:60],
                "recentEvents": recent_events[:80],
            },
            "localInputStats": {
                "hoursCount": len(hourly_rows),
                "totals": metric_totals,
                "hourly": hourly_rows[-48:],
            },
        }
        with self._lock:
            self._exposure_cache = (cache_key, result)
        return result

    # ------------------------------------------------------------------ histogram & public API handlers

    def _build_histogram(self, snap: dict[str, Any], *, window: str = "all", num_buckets: int = 48) -> dict[str, Any]:
        tasks = list(snap["tasksById"].values())
        timed = [t for t in tasks if t.get("created") is not None]
        lanes = ("mint", "periwinkle", "coral", "butter")
        if not timed:
            return {
                "window": window,
                "bucketSec": 0,
                "startTs": None,
                "endTs": None,
                "maxLaneCount": 0,
                "laneTotals": {k: 0 for k in lanes},
                "buckets": [],
                "timeTicks": [],
            }

        now_ts = time.time()
        all_min = min(float(t["created"]) for t in timed)
        all_max = max(float(t["created"]) for t in timed)
        w = (window or "all").strip().lower()
        if w == "1h":
            start_ts = max(all_min, max(all_max, now_ts) - 3600.0)
            end_ts = max(all_max, start_ts + 60.0)
        elif w == "6h":
            start_ts = max(all_min, max(all_max, now_ts) - 6 * 3600.0)
            end_ts = max(all_max, start_ts + 60.0)
        elif w == "24h":
            start_ts = max(all_min, max(all_max, now_ts) - 24 * 3600.0)
            end_ts = max(all_max, start_ts + 60.0)
        else:
            w = "all"
            start_ts = all_min
            end_ts = max(all_max, all_min + 60.0)

        span = max(60.0, end_ts - start_ts)
        nb = max(12, min(72, int(num_buckets)))
        bucket_sec = span / nb
        buckets: list[dict[str, Any]] = []
        for i in range(nb):
            b0 = start_ts + i * bucket_sec
            b1 = start_ts + (i + 1) * bucket_sec
            dt_local = datetime.fromtimestamp(b0).astimezone()
            buckets.append(
                {
                    "index": i,
                    "startTs": round(b0, 3),
                    "endTs": round(b1, 3),
                    "startUtc": _utc_iso(b0),
                    "label": dt_local.strftime("%H:%M"),
                    "mint": 0,
                    "periwinkle": 0,
                    "coral": 0,
                    "butter": 0,
                    "carbon": 0,
                    "totalTasks": 0,
                    "commands": 0,
                    "items": 0,
                }
            )

        lane_totals: Counter[str] = Counter()
        for t in timed:
            ts = float(t["created"])
            if ts < start_ts - 1e-6 or ts > end_ts + 1e-6:
                continue
            idx = int((ts - start_ts) / bucket_sec)
            idx = max(0, min(nb - 1, idx))
            b = buckets[idx]
            tone = str(t.get("tone") or "mint")
            lane_key = tone if tone in lanes else "mint"
            b[lane_key] += 1
            if tone == "carbon":
                b["carbon"] += 1
            b["totalTasks"] += 1
            b["commands"] += int(t.get("commandCount") or 0)
            b["items"] += int(t.get("linkedHistoryCount") or 0)
            lane_totals[lane_key] += 1

        max_lane = max(
            (max(b["mint"], b["periwinkle"], b["coral"], b["butter"]) for b in buckets),
            default=0,
        )
        tick_indices = sorted({0, nb // 4, nb // 2, (3 * nb) // 4, nb - 1})
        ticks = [
            {
                "index": ti,
                "pct": round((ti / max(1, nb - 1)) * 100.0, 2),
                "label": buckets[ti]["label"],
            }
            for ti in tick_indices
        ]
        return {
            "window": w,
            "bucketSec": round(bucket_sec, 1),
            "startTs": round(start_ts, 3),
            "endTs": round(end_ts, 3),
            "maxLaneCount": max_lane,
            "laneTotals": {k: int(lane_totals.get(k, 0)) for k in lanes},
            "buckets": buckets,
            "timeTicks": ticks,
        }

    def get_status(self, *, account: str | None = None, window: str = "all") -> dict[str, Any]:
        acc_id, db_path, accounts = self._resolve_account_db(account)
        pt = self._passthrough_status_fn() if self._passthrough_status_fn is not None else {}
        backup = self._compute_backup_status()
        resolved_app = self._resolve_skydive_app_path()
        app_exists = resolved_app is not None
        app_path_str = str(resolved_app or self.skydive_app_path)

        if not acc_id or not db_path:
            exposure = self.get_exposure()
            return {
                "ok": True,
                "installed": False,
                "activeAccount": None,
                "accounts": [],
                "live": {
                    "running": False,
                    "rtcActive": False,
                    "appBundlePresent": app_exists,
                    "appBundlePath": app_path_str,
                },
                "summary": None,
                "allAccountsExpiry": None,
                "histogram": None,
                "backup": backup,
                "permissionsSummary": {
                    "approvedAppsCount": exposure["permissions"]["approvedAppsCount"],
                    "messagesReadAllowAll": exposure["permissions"]["messagesReadAllowAll"],
                    "messagesSendAllowAll": exposure["permissions"]["messagesSendAllowAll"],
                    "skysightEvents": exposure["skysight"]["totalEvents"],
                    "skysightSuppressed": exposure["skysight"]["suppressedEvents"],
                },
                "preferences": exposure["permissions"].get("preferences") or {},
                "transport": self._build_transport_report(pt, has_local_db=False, has_skysight=exposure["skysight"]["segmentsCount"] > 0),
                "coverageAudit": None,
            }

        snap = self._load_db_snapshot(acc_id, db_path)
        summary = snap["summary"]
        exposure = self.get_exposure(earliest_skydive_task_ts=summary.get("earliestTaskCreated"))
        sess = snap["session"]
        rtc = snap["rtc"]
        is_running = bool(sess.get("writerAlive"))
        histogram = self._build_histogram(snap, window=window)

        # Compute expiry minimum across ALL discovered accounts so secondary accounts cannot silently expire.
        min_hours: float | None = summary.get("earliestHoursRemaining")
        min_exp_utc: str | None = summary.get("earliestExpiresUtc")
        min_acc_id: str | None = acc_id if min_hours is not None else None
        secondary_24h: list[dict[str, Any]] = []
        for acc_meta in accounts:
            other_id = str(acc_meta["accountId"])
            if other_id == acc_id:
                continue
            try:
                other_snap = self._load_db_snapshot(other_id, Path(acc_meta["dbPath"]))
                other_sum = other_snap["summary"]
            except Exception:
                continue
            o_hours = other_sum.get("earliestHoursRemaining")
            if o_hours is not None and (min_hours is None or float(o_hours) < float(min_hours)):
                min_hours = float(o_hours)
                min_exp_utc = other_sum.get("earliestExpiresUtc")
                min_acc_id = other_id
            exp_24 = int(other_sum.get("expiringWithin24h") or 0)
            exp_past = int(other_sum.get("expiredAlready") or 0)
            if exp_24 > 0 or exp_past > 0 or (o_hours is not None and float(o_hours) <= 24.0):
                secondary_24h.append(
                    {
                        "accountId": other_id,
                        "shortId": acc_meta.get("shortId") or other_id[:10],
                        "expiringWithin24h": exp_24,
                        "expiredAlready": exp_past,
                        "earliestHoursRemaining": o_hours,
                        "earliestExpiresUtc": other_sum.get("earliestExpiresUtc"),
                    }
                )
        all_accounts_expiry = {
            "accountsChecked": len(accounts),
            "minHoursRemaining": min_hours,
            "minExpiresUtc": min_exp_utc,
            "minAccountId": min_acc_id,
            "secondaryExpiringWithin24h": secondary_24h,
        }

        return {
            "ok": True,
            "installed": True,
            "activeAccount": acc_id,
            "accounts": accounts,
            "live": {
                "running": is_running,
                "writerPid": sess.get("writerPid"),
                "confirmed": sess.get("confirmed", False),
                "lastActivityUtc": sess.get("activityUtc"),
                "ageSeconds": sess.get("ageSeconds"),
                "revision": snap["state"].get("revision"),
                "nextTaskId": snap["state"].get("nextTaskId"),
                "rtcActive": bool(rtc.get("active")),
                "rtcReservationId": rtc.get("reservationId"),
                "appBundlePresent": app_exists,
                "appBundlePath": app_path_str,
            },
            "summary": summary,
            "allAccountsExpiry": all_accounts_expiry,
            "histogram": histogram,
            "tableCounts": snap["tableCounts"],
            "backup": backup,
            "preferences": exposure["permissions"].get("preferences") or {},
            "permissionsSummary": {
                "approvedAppsCount": exposure["permissions"]["approvedAppsCount"],
                "messagesReadAllowAll": exposure["permissions"]["messagesReadAllowAll"],
                "messagesSendAllowAll": exposure["permissions"]["messagesSendAllowAll"],
                "messagesReadPolicy": exposure["permissions"]["messagesRead"].get("readAccessPolicy"),
                "blocklistCount": len(exposure["permissions"]["observationRules"]["blocklist"]),
                "skysightEvents": exposure["skysight"]["totalEvents"],
                "skysightSuppressed": exposure["skysight"]["suppressedEvents"],
                "observedAppsCount": exposure["skysight"]["observedAppsCount"],
                "observedAndApprovedCount": exposure["skysight"]["observedAndApprovedCount"],
            },
            "transport": self._build_transport_report(
                pt,
                has_local_db=True,
                has_skysight=exposure["skysight"]["segmentsCount"] > 0,
            ),
            "coverageAudit": {
                "hiddenTasksCount": summary["tasksHidden"],
                "hiddenTasksPct": summary["tasksHiddenPct"],
                "expiring7dCount": summary["retentionBuckets"].get("7d", 0),
                "expiring30dCount": summary["retentionBuckets"].get("30d", 0),
                "earliestExpiresUtc": summary["earliestExpiresUtc"],
                "skysightSuppressedCount": exposure["skysight"]["suppressedEvents"],
                "sealedOpaqueRecordsCount": summary["historySealed"] + summary["filesTotal"],
                "sealedOpaquePreservedVerbatim": True,
                "plaintextUserTextCount": summary["historyPlaintext"],
                "unlinkedHistoryCount": summary["historyUnlinked"],
                "tlsVerificationIntact": bool(pt.get("tlsVerificationIntact", True)),
                "invariantsIntact": True,
            },
        }

    def _build_transport_report(
        self,
        pt: dict[str, Any],
        *,
        has_local_db: bool,
        has_skysight: bool,
    ) -> dict[str, Any]:
        running = bool(pt.get("running"))
        raw_base = str(pt.get("baseUrl") or "")
        base_url = raw_base if running and raw_base and not raw_base.endswith(":0") else None
        chatgpt_base = (str(pt.get("chatgptBaseUrl") or f"{base_url}/chatgpt") if base_url else None)
        openai_base = (str(pt.get("openaiBaseUrl") or f"{base_url}/openai/v1") if base_url else None)
        skydive_matches = int(pt.get("skydiveMatchesCaptured") or 0)
        ephemeral_port = not bool((os.environ.get("TF_PASSTHROUGH_PORT") or "").strip())
        setup_snippets = (
            {
                "openaiApi": f"OPENAI_BASE_URL={openai_base}",
                "codexChatgpt": (
                    f'codex -c model_provider=tfchatgpt -c model_reasoning_summary=detailed '
                    f'-c model_providers.tfchatgpt.name=tfchatgpt '
                    f'-c model_providers.tfchatgpt.base_url={chatgpt_base}/backend-api/codex '
                    f'-c model_providers.tfchatgpt.wire_api=responses '
                    f'-c model_providers.tfchatgpt.requires_openai_auth=true '
                    f'-c model_providers.tfchatgpt.supports_websockets=false'
                ),
            }
            if running and base_url and openai_base and chatgpt_base
            else None
        )
        return {
            "loggerRunning": running,
            "baseUrl": base_url,
            "chatgptBaseUrl": chatgpt_base,
            "openaiBaseUrl": openai_base,
            "ephemeralPort": ephemeral_port,
            "transportCaveat": (
                "The Codex pass-through snippet disables WebSockets (supports_websockets=false) and uses an ephemeral "
                "loopback port across restarts unless TF_PASSTHROUGH_PORT is set. Use it for explicit local capture "
                "sessions rather than a permanent shell default."
            ),
            "requestsCaptured": int(pt.get("requestsCaptured") or 0),
            "skydiveMatchesCaptured": skydive_matches,
            "lastMatchingRequestUtc": pt.get("lastSkydiveMatchUtc"),
            "endpointCounts": dict(pt.get("endpointCounts") or {}),
            "tlsVerificationIntact": bool(pt.get("tlsVerificationIntact", True)),
            "lanes": [
                {
                    "id": "local_sqlite",
                    "label": "Skydive Local SQLite",
                    "provenance": "recorded_by_skydive",
                    "status": "captured" if has_local_db else "not_found",
                    "detail": "Direct read-only WAL inspection of tasks, history envelopes, relationships, and verbatim sealed ciphertext.",
                },
                {
                    "id": "skysight_desktop",
                    "label": "Skysight Desktop Observations",
                    "provenance": "observed_on_this_mac",
                    "status": "captured" if has_skysight else "not_found",
                    "detail": "Local plaintext segments and suppression counts under CUAService caches; actor attribution is Mac-wide.",
                },
                {
                    "id": "managed_codex_passthrough",
                    "label": "Managed Codex / OpenAI HTTP+SSE Pass-Through",
                    "provenance": "captured_through_insights",
                    "status": "captured" if skydive_matches > 0 else ("ready" if running else "stopped"),
                    "detail": "Process-scoped 127.0.0.1 pass-through for Codex CUA and API-key clients with upstream TLS verification intact.",
                },
                {
                    "id": "native_webrtc",
                    "label": "Native Skydive WebRTC / Video & Audio",
                    "provenance": "unobserved",
                    "status": "unobserved",
                    "detail": "Native media stream does not use the HTTP/SSE pass-through; local rtc_reservation signals active session state. TLS is unchanged.",
                },
                {
                    "id": "sealed_ciphertext",
                    "label": "Sealed History & File Ciphertext",
                    "provenance": "recorded_by_skydive",
                    "status": "sealed_verbatim",
                    "detail": "Preserved 100% verbatim with SHA-256 digests and exact locators; cryptographic boundary is respected.",
                },
            ],
            "setupSnippets": setup_snippets,
        }

    def list_tasks(
        self,
        *,
        account: str | None = None,
        filter_mode: str = "all",
        tone: str = "",
        q: str = "",
        start_ts: float | None = None,
        end_ts: float | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> dict[str, Any]:
        acc_id, db_path, _ = self._resolve_account_db(account)
        if not acc_id or not db_path:
            return {"ok": True, "installed": False, "total": 0, "items": []}
        snap = self._load_db_snapshot(acc_id, db_path)
        needle = q.strip().lower()
        fm = (filter_mode or "all").strip().lower()
        tone_f = (tone or "").strip().lower()
        items: list[dict[str, Any]] = []
        for tid in snap["taskIdsSorted"]:
            t = snap["tasksById"][tid]
            if fm == "hidden" and not t["hidden"]:
                continue
            elif fm == "visible" and t["hidden"]:
                continue
            elif fm == "typed" and t["source"] != "typed":
                continue
            elif fm == "spoken" and t["source"] != "spoken_summary":
                continue
            elif fm == "friction" and not t.get("hasFriction"):
                continue
            elif fm == "paused" and "paused" not in (t.get("frictionFlags") or []):
                continue
            elif fm in ("multi_agent", "obs_audio", "window_layout", "hands_off", "freeze_mic", "settings_meta", "general"):
                if t.get("theme") != fm:
                    continue
            if tone_f and tone_f != "all" and t.get("tone") != tone_f:
                continue
            if start_ts is not None:
                cts = t.get("created")
                if cts is None or float(cts) < float(start_ts):
                    continue
            if end_ts is not None:
                cts = t.get("created")
                if cts is None or float(cts) > float(end_ts):
                    continue
            if needle:
                hay = f"{t['id']} {t['title']} {t['request']} {t['reason']} {t['source']} {t.get('theme') or ''} {' '.join(t.get('frictionFlags') or [])}".lower()
                if needle not in hay:
                    continue
            items.append(t)
        total = len(items)
        eff_offset = max(0, int(offset))
        eff_limit = max(1, min(500, int(limit)))
        page = items[eff_offset : eff_offset + eff_limit]
        return {
            "ok": True,
            "installed": True,
            "accountId": acc_id,
            "total": total,
            "offset": eff_offset,
            "limit": eff_limit,
            "hasMore": (eff_offset + len(page)) < total,
            "items": page,
        }

    # ------------------------------------------------------------------ local Skydive session management mutations

    def _invalidate_exposure_cache(self) -> None:
        with self._lock:
            self._exposure_cache = None

    @staticmethod
    def _load_existing_json_dict(path: Path, label: str) -> dict[str, Any]:
        """Load an existing JSON object safely, refusing to overwrite corrupt or unreadable files."""
        if not path.exists():
            return {}
        cur, err = _read_json_safe(path)
        if err is not None:
            raise RuntimeError(
                f"Refusing to overwrite {label} ({path.name}) because existing file could not be read cleanly: {err}"
            )
        if not isinstance(cur, dict):
            raise RuntimeError(
                f"Refusing to overwrite {label} ({path.name}) because existing JSON root is not an object"
            )
        return dict(cur)

    def _active_rtc_and_writer_pid(self) -> tuple[bool, int | None]:
        rtc_active = False
        writer_pid: int | None = None
        for acc_meta in self._discover_accounts():
            try:
                snap = self._load_db_snapshot(str(acc_meta["accountId"]), Path(acc_meta["dbPath"]))
            except Exception:
                continue
            if snap.get("rtc", {}).get("active"):
                rtc_active = True
            sess = snap.get("session") or {}
            if writer_pid is None and sess.get("writerAlive") and sess.get("writerPid"):
                writer_pid = int(sess["writerPid"])
        return rtc_active, writer_pid

    def control_app(self, *, action: str, force: bool = False) -> dict[str, Any]:
        """Safe, allowlisted local Skydive process & macOS settings control (argv-only, no shell=True)."""
        act = (action or "").strip().lower()
        if act not in _ALLOWED_CONTROL_ACTIONS:
            raise ValueError(f"Unsupported Skydive control action: {action!r}")

        resolved_app = self._resolve_skydive_app_path()
        open_argv = (
            ["/usr/bin/open", "-a", str(resolved_app)]
            if resolved_app is not None
            else ["/usr/bin/open", "-b", SKYDIVE_BUNDLE_ID]
        )

        if act in ("focus", "launch"):
            rc, out, err = self._run_argv(open_argv)
            if rc != 0:
                raise RuntimeError(err.strip() or out.strip() or f"open exited with status {rc}")
            return {"ok": True, "action": act, "detail": "Brought Skydive to front"}

        if act in ("stop", "restart"):
            rtc_active, writer_pid = self._active_rtc_and_writer_pid()
            if rtc_active and not force:
                return {
                    "ok": False,
                    "status": 409,
                    "code": "rtc_active",
                    "action": act,
                    "error": (
                        "Skydive has an active live voice or RTC session. Confirm with force=true to "
                        f"{act} without accidentally dropping the live session."
                    ),
                }

        if act == "stop":
            rc, out, err = self._run_argv(
                ["/usr/bin/osascript", "-e", f'tell application id "{SKYDIVE_BUNDLE_ID}" to quit']
            )
            if rc != 0:
                raise RuntimeError(err.strip() or out.strip() or f"osascript quit exited with status {rc}")
            return {"ok": True, "action": act, "detail": "Sent graceful quit to Skydive"}

        if act == "restart":
            # Graceful quit first so SQLite WAL checkpoints cleanly, then wait for exit before relaunch.
            self._run_argv(
                ["/usr/bin/osascript", "-e", f'tell application id "{SKYDIVE_BUNDLE_ID}" to quit']
            )
            if self._command_runner is None:
                if writer_pid is not None:
                    deadline = time.monotonic() + 6.0
                    while _pid_alive(writer_pid) and time.monotonic() < deadline:
                        time.sleep(0.2)
                    time.sleep(0.2)
                else:
                    time.sleep(1.2)
            rc, out, err = self._run_argv(open_argv)
            if rc != 0:
                raise RuntimeError(err.strip() or out.strip() or f"relaunch exited with status {rc}")
            return {"ok": True, "action": act, "detail": "Restarted Skydive cleanly"}

        if act == "open_accessibility":
            rc, out, err = self._run_argv(
                ["/usr/bin/open", "x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility"]
            )
            if rc != 0:
                raise RuntimeError(err.strip() or out.strip() or f"open exited with status {rc}")
            return {"ok": True, "action": act, "detail": "Opened macOS Accessibility privacy pane"}

        # open_screen_recording
        rc, out, err = self._run_argv(
            ["/usr/bin/open", "x-apple.systempreferences:com.apple.preference.security?Privacy_ScreenCapture"]
        )
        if rc != 0:
            raise RuntimeError(err.strip() or out.strip() or f"open exited with status {rc}")
        return {"ok": True, "action": act, "detail": "Opened macOS Screen Recording privacy pane"}

    def set_app_approval(self, *, bundle_id: str, approved: bool) -> dict[str, Any]:
        """Toggle an app between Hands-On (approved for Skydive clicks) and Guide Only (Hands-Off)."""
        bid = (bundle_id or "").strip()
        if not _SAFE_BUNDLE_ID_RE.fullmatch(bid):
            raise ValueError(f"Invalid bundleId: {bundle_id!r}")
        soft_dir = self.cua_group_dir / "Library" / "Application Support" / "Software"
        path = soft_dir / "ComputerUseAppApprovals.json"
        with self._config_write_lock:
            obj = self._load_existing_json_dict(path, "ComputerUse app approvals")
            existing = [str(x) for x in (obj.get("approvedBundleIdentifiers") or []) if isinstance(x, str) and x.strip()]
            if approved:
                if bid not in existing:
                    existing.append(bid)
            else:
                existing = [x for x in existing if x != bid]
            obj["approvedBundleIdentifiers"] = existing
            _atomic_write_json(path, obj)
        self._invalidate_exposure_cache()
        return {
            "ok": True,
            "bundleId": bid,
            "approved": bool(approved),
            "approvedBundleIdentifiers": existing,
            "approvedAppsCount": len(existing),
        }

    def set_messages_policy(
        self,
        *,
        read_allow_all: bool | None = None,
        send_allow_all: bool | None = None,
    ) -> dict[str, Any]:
        """Lock or unlock Skydive's blanket Apple Messages read/send permissions."""
        if read_allow_all is None and send_allow_all is None:
            raise ValueError("Specify readAllowAll and/or sendAllowAll")
        soft_dir = self.cua_group_dir / "Library" / "Application Support" / "Software"
        read_path = soft_dir / "MessagesReadDecisions.json"
        send_path = soft_dir / "MessagesSendApprovals.json"

        with self._config_write_lock:
            if read_allow_all is not None:
                read_obj = self._load_existing_json_dict(read_path, "Messages read policy")
                read_obj["readAccessPolicy"] = "allowAllChats" if read_allow_all else "askPerChat"
                read_obj.setdefault("chats", {})
                _atomic_write_json(read_path, read_obj)
            else:
                cur_read, _ = _read_json_safe(read_path)
                read_obj = dict(cur_read) if isinstance(cur_read, dict) else {"chats": {}}

            if send_allow_all is not None:
                send_obj = self._load_existing_json_dict(send_path, "Messages send policy")
                send_obj["allowAllChats"] = bool(send_allow_all)
                send_obj.setdefault("approvedChats", {})
                _atomic_write_json(send_path, send_obj)
            else:
                cur_send, _ = _read_json_safe(send_path)
                send_obj = dict(cur_send) if isinstance(cur_send, dict) else {"approvedChats": {}}

        self._invalidate_exposure_cache()
        return {
            "ok": True,
            "messagesReadAllowAll": read_obj.get("readAccessPolicy") == "allowAllChats",
            "messagesReadPolicy": read_obj.get("readAccessPolicy"),
            "messagesSendAllowAll": bool(send_obj.get("allowAllChats", False)),
        }

    def set_observation_block(self, *, bundle_id: str, blocked: bool) -> dict[str, Any]:
        """Add or remove an app bundle ID from Skysight's observation.blocklist."""
        bid = (bundle_id or "").strip()
        if not _SAFE_BUNDLE_ID_RE.fullmatch(bid):
            raise ValueError(f"Invalid bundleId: {bundle_id!r}")
        with self._config_write_lock:
            obj = self._load_existing_json_dict(self.skysight_settings_path, "Skysight settings")
            obs = dict(obj.get("observation")) if isinstance(obj.get("observation"), dict) else {}
            obs.setdefault("allowlist", [])
            obs.setdefault("defaultApplicationBehavior", "observe")
            obs.setdefault("defaultURLBehavior", "observe")
            raw_list = list(obs.get("blocklist") or [])

            def _entry_bid(item: Any) -> str:
                if isinstance(item, str):
                    return item.strip()
                if isinstance(item, dict):
                    return str(item.get("bundleID") or item.get("bundleIdentifier") or item.get("bundleId") or "").strip()
                return ""

            filtered = [item for item in raw_list if _entry_bid(item) != bid]
            if blocked:
                filtered.append({"bundleID": bid, "scope": "app"})
            obs["blocklist"] = filtered
            obj["observation"] = obs
            _atomic_write_json(self.skysight_settings_path, obj)
        self._invalidate_exposure_cache()
        return {
            "ok": True,
            "bundleId": bid,
            "blocked": bool(blocked),
            "blocklistCount": len(filtered),
            "blocklist": filtered,
        }

    def set_preferences(
        self,
        *,
        launcher_input: str | None = None,
        cursor_speed: str | None = None,
    ) -> dict[str, Any]:
        """Update allowlisted Skydive user defaults (launcherInput voiceWithEditor|voice|text, cursorSpeed slow|normal|fast)."""
        if launcher_input is None and cursor_speed is None:
            raise ValueError("Specify launcherInput and/or cursorSpeed")
        updates: dict[str, str] = {}
        if launcher_input is not None:
            raw_li = str(launcher_input).strip()
            canonical = _ALLOWED_LAUNCHER_INPUT_MAP.get(raw_li.lower())
            if canonical is None:
                raise ValueError(f"Invalid launcherInput: {launcher_input!r}")
            updates["skydive.launcherInput"] = canonical
        if cursor_speed is not None:
            v = str(cursor_speed).strip().lower()
            if v not in _ALLOWED_CURSOR_SPEED:
                raise ValueError(f"Invalid cursorSpeed: {cursor_speed!r}")
            updates["skydive.cursorSpeed"] = v

        # When targeting the standard macOS defaults domain (not a test temp plist), use `/usr/bin/defaults write`
        # so cfprefsd flushes cleanly; in isolated test dirs update the plist directly too.
        use_defaults_cmd = (self.prefs_path == DEFAULT_SKYDIVE_PREFS) or (self._command_runner is not None)
        with self._config_write_lock:
            if use_defaults_cmd:
                for k, v in updates.items():
                    rc, out, err = self._run_argv(["/usr/bin/defaults", "write", SKYDIVE_BUNDLE_ID, k, "-string", v])
                    if rc != 0:
                        raise RuntimeError(err.strip() or out.strip() or f"defaults write failed for {k}")

            if self.prefs_path != DEFAULT_SKYDIVE_PREFS:
                pl: dict[str, Any] = {}
                if self.prefs_path.is_file():
                    try:
                        loaded = plistlib.loads(self.prefs_path.read_bytes())
                    except Exception as exc:
                        raise RuntimeError(
                            f"Refusing to overwrite corrupt Skydive preferences plist ({self.prefs_path.name}): {exc}"
                        ) from exc
                    if not isinstance(loaded, dict):
                        raise RuntimeError(
                            f"Refusing to overwrite non-dict Skydive preferences plist ({self.prefs_path.name})"
                        )
                    pl = loaded
                pl.update(updates)
                self.prefs_path.parent.mkdir(parents=True, exist_ok=True)
                self.prefs_path.write_bytes(plistlib.dumps(pl, fmt=plistlib.FMT_BINARY))

        self._invalidate_exposure_cache()
        return {
            "ok": True,
            "launcherInput": updates.get("skydive.launcherInput"),
            "cursorSpeed": updates.get("skydive.cursorSpeed"),
            "updated": updates,
        }

    def run_backup_now(self) -> dict[str, Any]:
        """Run an immediate immutable Skydive + Skysight snapshot via captureRaw.py before 7-day expiry."""
        repo_root = Path(__file__).resolve().parents[2]
        capture_script = repo_root / "v2" / "lake" / "captureRaw.py"
        if not capture_script.is_file():
            raise FileNotFoundError(f"captureRaw.py not found at {capture_script}")
        snap_name = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S_skydiveLive")
        argv = [sys.executable, str(capture_script), "--skip-missing", "--signal-empty", snap_name, *SKYDIVE_CAPTURE_SOURCES]
        env = dict(
            os.environ,
            TF_LAKE_DIR=str(self.lake_dir.absolute()),
            TF_SKYDIVE_APP_SUPPORT=str(self.app_support_dir.absolute()),
            TF_SKYDIVE_GROUP_DIR=str(self.skydive_group_dir.absolute()),
            TF_CUA_GROUP_DIR=str(self.cua_group_dir.absolute()),
            TF_SKYSIGHT_SETTINGS_PATH=str(self.skysight_settings_path.absolute()),
            TF_SKYDIVE_PREFS_PATH=str(self.prefs_path.absolute()),
        )
        if sys.platform == "darwin":
            env.setdefault("TF_LAKE_SEAL_UCHG", "1")
        rc, out, err = self._run_argv(argv, timeout_s=120.0, env=env)
        if rc == 3:  # --signal-empty
            raise FileNotFoundError(
                "No local Skydive files found yet. Launch Skydive and run at least one task before backing up."
            )
        if rc != 0:
            raise RuntimeError((err or out or f"captureRaw exited with status {rc}").strip()[-600:])
        snapshot = self.lake_dir / "raw" / snap_name
        manifest = json.loads((snapshot / "manifest.json").read_text(encoding="utf-8"))
        files_count = int(manifest.get("filesCount") or 0)
        permission_gaps = manifest.get("permission_gaps") or []
        if files_count == 0:
            if permission_gaps:
                keys = ", ".join(str(g.get("key") or "unknown") for g in permission_gaps)
                raise PermissionError(
                    f"Backup copied 0 files because macOS blocked access to {keys}. "
                    "Grant Full Disk Access and retry."
                )
            raise FileNotFoundError(
                "No local Skydive files found yet. Launch Skydive and run at least one task before backing up."
            )
        missing = {entry.split()[0] for entry in manifest["missing"]}
        return {
            "ok": True,
            "snapshot": snap_name,
            "filesCount": files_count,
            "outputTail": (out or "").strip()[-600:],
            "backup": self._compute_backup_status(),
            "capturedSources": manifest["capturedSources"],
            "skippedSources": [key for key in SKYDIVE_CAPTURE_SOURCES if key in missing],
            "permissionGaps": permission_gaps,
        }

    def list_history(
        self,
        *,
        account: str | None = None,
        task_id: int | None = None,
        unlinked: bool = False,
        kind: str | None = None,
        order: str | None = None,
        tail: bool = False,
        limit: int = 150,
        offset: int = 0,
    ) -> dict[str, Any]:
        acc_id, db_path, _ = self._resolve_account_db(account)
        if not acc_id or not db_path:
            return {"ok": True, "installed": False, "total": 0, "offset": 0, "limit": 0, "hasMore": False, "items": []}
        snap = self._load_db_snapshot(acc_id, db_path)
        if task_id is not None:
            ids = list(snap["taskToHistory"].get(int(task_id), ()))
            # Chronological inside a task timeline unless desc explicitly requested
            if (order or "").strip().lower() != "desc":
                ids.reverse()
        elif unlinked:
            ids = list(snap["unlinkedHistory"])
        else:
            ids = list(snap["historyOrder"])

        kind_f = (kind or "").strip().lower()
        filtered: list[dict[str, Any]] = []
        now_ts = time.time()
        for hid in ids:
            rec = snap["historyById"].get(hid)
            if not rec:
                continue
            if kind_f and kind_f != "all" and rec["kind"].lower() != kind_f:
                continue
            item = dict(rec)
            if item.get("expiresAt") is not None:
                item["hoursRemaining"] = round((float(item["expiresAt"]) - now_ts) / 3600.0, 1)
            filtered.append(item)

        total = len(filtered)
        eff_limit = max(1, min(500, int(limit)))
        if tail and total > eff_limit:
            eff_offset = max(0, total - eff_limit)
        else:
            eff_offset = max(0, int(offset))
        page = filtered[eff_offset : eff_offset + eff_limit]
        files_for_task = []
        if task_id is not None:
            for fid in snap["taskToFiles"].get(int(task_id), ()):
                fobj = snap["filesById"].get(fid)
                if fobj:
                    files_for_task.append(fobj)
        return {
            "ok": True,
            "installed": True,
            "accountId": acc_id,
            "taskId": task_id,
            "unlinked": unlinked,
            "total": total,
            "offset": eff_offset,
            "limit": eff_limit,
            "hasMore": (eff_offset + len(page)) < total,
            "truncatedBefore": eff_offset > 0,
            "items": page,
            "files": files_for_task,
        }

    def get_record_detail(
        self,
        *,
        record_kind: str,
        record_id: str,
        account: str | None = None,
    ) -> dict[str, Any]:
        """Return 100% verbatim source record including full ciphertext, raw JSON, and SHA-256."""
        rk = (record_kind or "").strip().lower()
        rid = (record_id or "").strip()
        if not rid or not _SAFE_RECORD_ID_RE.fullmatch(rid):
            raise ValueError(f"Invalid record id: {record_id!r}")

        if rk == "skysight_event":
            if ":" not in rid:
                raise ValueError("skysight_event recordId must be '<segmentId>:<lineNo>'")
            seg_id, line_str = rid.rsplit(":", 1)
            if "/" in seg_id or "\\" in seg_id or ".." in seg_id:
                raise ValueError("Invalid Skysight segment id")
            line_num = int(line_str)
            seg_root = (self.cua_group_dir / "Library" / "Caches" / "ComputerUse" / "Skysight" / "segments").resolve()
            ev_path = (seg_root / seg_id / "events.jsonl").resolve()
            if not ev_path.is_relative_to(seg_root) or not ev_path.is_file():
                raise FileNotFoundError(f"Skysight segment not found: {seg_id}")
            with ev_path.open("rb") as fh:
                cur = 0
                while True:
                    offset = fh.tell()
                    raw = fh.readline()
                    if not raw:
                        break
                    cur += 1
                    if cur == line_num:
                        stripped = raw.strip()
                        raw_text = stripped.decode("utf-8", "replace")
                        try:
                            parsed = json.loads(raw_text)
                        except json.JSONDecodeError:
                            parsed = None
                        return {
                            "ok": True,
                            "recordKind": "skysight_event",
                            "recordId": rid,
                            "provenance": "observed_on_this_mac",
                            "locator": f"{seg_id}/events.jsonl#L{line_num}@B{offset}",
                            "rawSha256": _sha256_bytes(stripped),
                            "rawBytes": len(stripped),
                            "parsed": parsed,
                            "rawJson": raw_text,
                        }
            raise FileNotFoundError(f"Skysight line not found: {rid}")

        acc_id, db_path, _ = self._resolve_account_db(account)
        if not acc_id or not db_path:
            raise FileNotFoundError("Skydive primary.sqlite3 is not present on this machine")

        con = _open_live_sqlite_ro(db_path)
        try:
            if rk == "task":
                tid = int(rid)
                row = con.execute("SELECT id, record, wire_bytes FROM tasks WHERE id = ?", (tid,)).fetchone()
                if not row:
                    raise FileNotFoundError(f"Skydive task {tid} not found")
                raw_bytes = bytes(row[1]) if isinstance(row[1], (bytes, bytearray)) else str(row[1]).encode("utf-8")
                raw_text = raw_bytes.decode("utf-8", "replace")
                try:
                    parsed = json.loads(raw_text)
                except json.JSONDecodeError:
                    parsed = None
                return {
                    "ok": True,
                    "recordKind": "task",
                    "recordId": str(tid),
                    "accountId": acc_id,
                    "provenance": "recorded_by_skydive",
                    "locator": f"tasks/id={tid}/record",
                    "wireBytes": int(row[2] or 0),
                    "rawSha256": _sha256_bytes(raw_bytes),
                    "rawBytes": len(raw_bytes),
                    "parsed": parsed,
                    "rawJson": raw_text,
                }

            if rk == "history_item":
                row = con.execute(
                    "SELECT id, kind, created, expires_at, revision, record FROM history_items WHERE id = ?",
                    (rid,),
                ).fetchone()
                if not row:
                    raise FileNotFoundError(f"Skydive history item {rid} not found")
                raw_bytes = bytes(row[5]) if isinstance(row[5], (bytes, bytearray)) else str(row[5]).encode("utf-8")
                raw_text = raw_bytes.decode("utf-8", "replace")
                try:
                    parsed = json.loads(raw_text)
                except json.JSONDecodeError:
                    parsed = None
                ctxt = parsed.get("ciphertext") if isinstance(parsed, dict) else None
                c_sha = _sha256_str(ctxt) if isinstance(ctxt, str) and ctxt else None
                return {
                    "ok": True,
                    "recordKind": "history_item",
                    "recordId": str(row[0]),
                    "accountId": acc_id,
                    "kind": str(row[1]),
                    "createdUtc": _utc_iso(_parse_ts_safe(row[2])),
                    "expiresUtc": _utc_iso(_parse_ts_safe(row[3])),
                    "revision": int(row[4] or 0),
                    "provenance": "recorded_by_skydive",
                    "locator": (
                        f"history_items/id={row[0]}/revision={row[4]}/record#/ciphertext"
                        if ctxt
                        else f"history_items/id={row[0]}/revision={row[4]}/record"
                    ),
                    "sealed": bool(ctxt),
                    "ciphertext": ctxt,
                    "ciphertextSha256": c_sha,
                    "ciphertextBytes": len(ctxt.encode("utf-8", "surrogatepass")) if isinstance(ctxt, str) else 0,
                    "rawSha256": _sha256_bytes(raw_bytes),
                    "rawBytes": len(raw_bytes),
                    "parsed": parsed,
                    "rawJson": raw_text,
                }

            if rk == "file":
                row = con.execute(
                    "SELECT id, owner_task_id, revision, ciphertext, wire_bytes FROM files WHERE id = ?",
                    (rid,),
                ).fetchone()
                if not row:
                    raise FileNotFoundError(f"Skydive file {rid} not found")
                ctxt_str, ctxt_raw_bytes, ctxt_is_b64 = _decode_ciphertext_field(row[3])
                t_refs = (
                    [int(r[0]) for r in con.execute("SELECT task_id FROM file_task_refs WHERE file_id = ?", (rid,))]
                    if _table_exists(con, "file_task_refs")
                    else []
                )
                i_refs = (
                    [str(r[0]) for r in con.execute("SELECT item_id FROM file_item_refs WHERE file_id = ?", (rid,))]
                    if _table_exists(con, "file_item_refs")
                    else []
                )
                out_file: dict[str, Any] = {
                    "ok": True,
                    "recordKind": "file",
                    "recordId": str(row[0]),
                    "accountId": acc_id,
                    "ownerTaskId": row[1],
                    "revision": int(row[2] or 0),
                    "wireBytes": int(row[4] or 0),
                    "taskRefs": sorted(set(t_refs)),
                    "itemRefs": sorted(set(i_refs)),
                    "provenance": "recorded_by_skydive",
                    "locator": f"files/id={row[0]}/revision={row[2]}/ciphertext",
                    "sealed": bool(ctxt_raw_bytes),
                    "ciphertext": ctxt_str,
                    "ciphertextSha256": _sha256_bytes(ctxt_raw_bytes) if ctxt_raw_bytes else None,
                    "ciphertextBytes": len(ctxt_raw_bytes),
                }
                if ctxt_is_b64:
                    out_file["ciphertextEncoding"] = "base64"
                return out_file

            raise ValueError(f"Unsupported record kind: {record_kind!r}")
        finally:
            con.close()

    def iter_sse_updates(
        self,
        *,
        account: str | None = None,
        shutdown_event: threading.Event | None = None,
        max_events: int | None = None,
        poll_interval_s: float = 2.0,
    ) -> Iterator[str]:
        """Yield SSE frames notifying the UI when Skydive SQLite/WAL or Skysight files change."""
        emitted = 0

        def _fmt(event: str, data: dict[str, Any]) -> str:
            return f"event: {event}\ndata: {json.dumps(data, separators=(',', ':'))}\n\n"

        def _current_sig() -> tuple[Any, ...]:
            _, db_path, _ = self._resolve_account_db(account)
            db_sig = _sqlite_wal_sig(db_path) if db_path else None
            return (db_sig, self._exposure_sig())

        try:
            last_sig = _current_sig()
            initial = self.get_status(account=account)
        except Exception as exc:
            yield _fmt("error", {"ok": False, "error": str(exc)})
            return

        yield _fmt("snapshot", initial)
        emitted += 1
        if max_events is not None and emitted >= max_events:
            return

        last_hb = time.monotonic()
        step = max(0.2, min(10.0, float(poll_interval_s)))
        while True:
            if shutdown_event is not None:
                if shutdown_event.wait(timeout=step):
                    return
            else:
                time.sleep(step)

            try:
                cur_sig = _current_sig()
            except Exception:
                cur_sig = last_sig

            if cur_sig != last_sig:
                last_sig = cur_sig
                yield _fmt("changed", {"tsUtc": _utc_iso(time.time()), "revisionChanged": True})
                emitted += 1
                last_hb = time.monotonic()
            elif (time.monotonic() - last_hb) >= 15.0:
                yield _fmt("heartbeat", {"tsUtc": _utc_iso(time.time())})
                emitted += 1
                last_hb = time.monotonic()

            if max_events is not None and emitted >= max_events:
                return
