# TenFour Insights

TenFour Insights monitors Skydive and local agent sessions on macOS. It stores snapshots, search data, and notes under `~/data/aiCorpus/`. The inspector listens on `127.0.0.1`.

## Quick Start

Use macOS, Python 3.12 to 3.14, and Node.js 20 or later. Install the Python dependencies with `uv` and build the web app.

```bash
git clone https://github.com/tenfour-labs/insights.git
cd insights
(cd v2 && uv sync)
(cd v2/inspector/web && npm ci && npm run build)
```

If you do not have `uv`, use these three commands in place of the `uv sync` line. Check that `python3` is a supported version.

```bash
python3 -m venv v2/.venv
v2/.venv/bin/python -m pip install --upgrade pip
v2/.venv/bin/python -m pip install 'cryptography>=44' 'duckdb>=1.1' 'pyarrow>=17' 'pytz>=2026.6' 'zstandard>=0.23'
```

Start the inspector from the repository root.

```bash
v2/.venv/bin/python v2/inspector/server.py --port 8420
```

Open [Skydive Monitor](http://127.0.0.1:8420). The monitor works before you build a warehouse.

### Build the archive

Run at least one task in Skydive or another supported agent. In a second terminal, start at the repository root. The first command captures a snapshot. The second reads the available sources into Parquet files and builds the DuckDB database.

```bash
bash v2/bin/dailyCapture.sh
cd v2 && .venv/bin/python bin/refreshWarehouse.py
```

The capture copies agent logs and five kinds of personal history: Chrome and Brave browsing history, zsh command history, the macOS app-usage database, VS Code file history, and Skysight screen observations. The copies stay in `~/data/aiCorpus/lake/raw/` on your Mac. To leave out everything in that list except Skysight, run `bash v2/bin/dailyCapture.sh --skip-personal-history`.

Restart the inspector after a refresh so it opens the new database. Add `--dry-run` to either command to preview it.

By default the readers also check live files. Use `--no-live` to read snapshots only or `--skydive-only` to run just the Skydive and Skysight reader. The build includes all existing Parquet partitions. Use `--json` for a report with each reader's status and event count.

### Optional Integrations (`New Chat` and `Teamups`)

Single-provider terminal chats use `herdr`. Multi-agent Teamups use `teamup`. Set `TF_TEAMUP_TOOL_DIR` to the directory that contains `teamup.py` and `board.py`. Workspace discovery starts in `~/projects`. Set `TF_ALLOWED_REPO_ROOTS` to a colon-separated list of directories to change it.

Skydive Monitor, Archive, Analytics, Training, and Backups work without either integration.

## Workspace Views

| View | What you can do |
| --- | --- |
| New Chat | Start a terminal chat with Claude, Codex, Gemini, or Hermes. |
| Skydive | Inspect tasks, find hidden or paused work, check expiry times, and hand off a task to New Chat. |
| Teamups | Replay runs, inspect shared boards, and check trace anchors. |
| Live | Watch Claude, Codex, Gemini, and terminal sessions as they happen. |
| Archive | Search prompts and logs by date or provider. Use BM25 or exact search and inspect the original records. |
| Lab and Backups | Review time and spend, curate training tasks, replay or compare versions, and check backup integrity. |

## Skydive and Skysight

TenFour Insights reads live task databases at `~/Library/Application Support/com.openai.sky.dive/Tasks/*/primary.sqlite3` with `mode=ro` and `PRAGMA query_only=ON`. The monitor shows hidden tasks, unlinked history, and the time left on records that expire after 7 or 30 days. You can inspect sealed ciphertext and its SHA-256 digest. Select **Backup** to capture available files before they expire.

Use **Focus**, **Restart**, or **Stop** to control Skydive. You can change `skydive.cursorSpeed` to `slow`, `normal`, or `fast`. The monitor displays `skydive.launcherInput` as read-only.

**Hands-Off & Locks** updates app permissions in `ComputerUseAppApprovals.json`, Messages access in `MessagesReadDecisions.json` and `MessagesSendApprovals.json`, and observation settings in `~/.codex/skysight/settings.json`. Restart Skydive if it still uses the previous settings.

The local API pass-through logger listens on `127.0.0.1` for `/openai/v1`, `/chatgpt`, and `/anthropic`. It verifies upstream TLS certificates, masks credentials in journals, and preserves the request and response bodies. The monitor identifies transports the logger cannot observe, such as native Skydive WebRTC audio and video.

## Local Storage Architecture

```text
~/data/aiCorpus/
  lake/raw/<snapshot>/          Write-once read-only snapshots of raw sources
  lake/manifest/                SHA-256 manifests, SHA256SUMS, hash-chained archiveSealChain.jsonl
  live/                         Live telemetry.sqlite, pass-through journals, watcher state
  curated/                      modelIntegrityLedger.jsonl
  warehouse/events/             Normalized Parquet partitions per product
  warehouse/corpus.duckdb       DuckDB query warehouse and FTS index
  warehouse/studioState.sqlite  Post-training curation grades, revisions, versions, RLVR runs
```

Set `TF_LAKE_DIR` and `TF_WAREHOUSE_DIR` to change the snapshot and Parquet directories. If you move the database, set `TF_WAREHOUSE_DB` to the same file path for the refresh and the inspector. DuckDB uses half of physical memory by default, with a minimum of 4 GB and a maximum of 64 GB. Set `TF_DUCKDB_MEMORY_LIMIT` to override it.

## Security & Trace Integrity

- Refuses non-loopback `--host` binds before opening databases or services.
- Enforces `Host`, exact-port `Origin`, `Sec-Fetch-Site`, CSP (`script-src 'self'; frame-ancestors 'none'`), and a per-launch `X-TF-Insights-Token` + `X-TF-Insights-Action` header on every POST route.
- Preserves raw model reasoning traces and opaque provider payloads (`ciphertext`, `encrypted_content`, `signature`, `redacted_thinking`) verbatim under `invariants.json` (`INV-01` through `INV-06`). See [SECURITY.md](SECURITY.md) for the full security model and vulnerability reporting instructions.

## Common Commands

Run each command from the repository root.

| Goal | Command |
| --- | --- |
| Start TenFour Insights | `v2/.venv/bin/python v2/inspector/server.py --port 8420` |
| 1. Capture a snapshot | `bash v2/bin/dailyCapture.sh` |
| 2 and 3. Write Parquet and build DuckDB | `cd v2 && .venv/bin/python bin/refreshWarehouse.py` |
| 2 only. Write Parquet | `cd v2 && .venv/bin/python bin/refreshWarehouse.py --skip-build` |
| 3 only. Rebuild DuckDB from existing Parquet | `cd v2 && .venv/bin/python build/buildWarehouse.py` |
| Run security and Skydive tests | `v2/.venv/bin/python -m unittest v2/inspector/testSecurityAudit.py v2/inspector/testSkydiveApi.py` |
| Run trace integrity invariant gate | `v2/.venv/bin/python -m unittest gates/test_traceIntegrityInvariants.py` |

## Affiliation

TenFour Insights is an independent open-source project. OpenAI does not sponsor or endorse it. Skydive, Skysight, Codex, and ChatGPT are OpenAI products, and other product names belong to their owners.

## License

Apache License 2.0. See [LICENSE](LICENSE).
