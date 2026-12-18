# Security Policy

TenFour Insights is a local-first observability and archive workbench. All services bind to local loopback interfaces and keep captured archives under `~/data/aiCorpus/` on the user's machine.

## Supported Versions

Security fixes apply to the current `main` branch under `v2/`.

## Data Captured

`v2/bin/dailyCapture.sh` copies agent logs, Skydive data, and Skysight screen observations. It also copies Chrome and Brave browsing history, zsh command history, the macOS app-usage database (`knowledgeC.db`), and VS Code file history. Pass `--skip-personal-history` to leave out those last four. Captures are written to `~/data/aiCorpus/lake/raw/` and are never uploaded by TenFour Insights. They can contain passwords, tokens, and private messages that appeared in the source files.

## Security Architecture

### Loopback-Only Binding

Both `v2/inspector/server.py` and `v2/capture/passthroughLogger.py` accept only `127.0.0.1`, `localhost`, or `::1` as bind hosts. Startup fails before opening databases or launching background services if a non-loopback address such as `0.0.0.0` is supplied. Do not expose either server directly on LAN or public interfaces.

### Request and Mutation Controls

Every `POST` route on the inspector server requires both `X-TF-Insights-Action: 1` and a per-launch `X-TF-Insights-Token` generated with `secrets.token_urlsafe(24)` at server startup. Requests carrying a foreign `Host` header, a foreign or `null` `Origin` header, a cross-port origin, or `Sec-Fetch-Site: cross-site` return `403`.

All HTML, JSON, error, and SSE responses set `Content-Security-Policy` (including `default-src 'self'`, `script-src 'self'`, `frame-ancestors 'none'`, `base-uri 'none'`, and `object-src 'none'`), `X-Frame-Options: DENY`, `X-Content-Type-Options: nosniff`, and `Referrer-Policy: no-referrer`. Responses omit `Access-Control-Allow-Origin`.

Static file serving resolves paths strictly inside the built `dist` directory and blocks `..` traversal, percent-encoded traversal, and symlink escapes. Terminal dispatch and live session launch commands enforce `--` argument separators, reject leading-dash flags and unsafe control characters such as `ESC` and `ETX`, and deny sensitive working directories such as `~/.ssh`.

### Transport Integrity and Local API Pass-Through Boundaries

Tier 1 local API pass-through logging (`v2/capture/passthroughLogger.py`) listens on `127.0.0.1` and forwards requests routed through documented endpoint variables (`ANTHROPIC_BASE_URL`, `OPENAI_BASE_URL`, and Codex `model_providers.tfchatgpt`). Upstream HTTPS connections keep standard system TLS verification (`ssl.create_default_context()`) intact. TenFour Insights installs no custom root CA, makes no TLS downgrade or certificate substitution, and leaves server-sealed opaque payloads (`encrypted_content`, `signature`, `ciphertext`) unmodified.

Loopback pass-through requests with foreign `Host` headers, any browser `Origin` header, or cross-site `Sec-Fetch-Site` headers return `403`. Malformed or negative chunk sizes return `400`, and request bodies larger than `256 MiB` return `413`.

Sensitive authentication headers (`Authorization`, `X-Api-Key`, `Api-Key`, `Cookie`, `Set-Cookie`, `Proxy-Authorization`, `X-Goog-Api-Key`, `X-Auth-Token`, `X-Codex-Turn-State`) and credential query parameters (`key`, `api_key`, `apikey`, `token`, `access_token`, `auth`, `secret`, `sig`, `signature`) forward upstream unaltered and are replaced with `[REDACTED_CREDENTIAL]` before writing to local JSONL journals. Request bodies, streaming SSE deltas, and provider-emitted traces are stored verbatim inside `~/data/aiCorpus/`; protect that directory with full-disk encryption (such as FileVault) and standard OS account permissions.

## Reporting a Vulnerability

Report suspected security issues privately through GitHub Security Advisories using the "Report a vulnerability" button on the repository's Security tab. Do not file public GitHub issues for unpatched vulnerabilities.

Include the affected file or route, exact reproduction steps against a loopback instance, observed versus expected behavior, and minimal test input.
