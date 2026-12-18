"""Tier 1 local 127.0.0.1 API pass-through logger for TF Insights.

Binds strictly to loopback 127.0.0.1 and forwards documented provider API traffic
(/anthropic/..., /openai/..., /custom/<name>/...) upstream with standard system TLS
verification intact. Captures full request bodies, streaming SSE chunks as they
arrive (including mid-stream disconnects/timeouts), usage metadata, and 100% raw
verbatim opaque provider payloads (encrypted_content, signature, redacted_thinking)
into a durable JSONL journal with monotonic sequence numbers and SHA-256 digests.
"""

from __future__ import annotations

import base64
import collections
import hashlib
import http.client
import json
import os
import socket
import ssl
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request
import uuid
import zlib
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

try:
    import zstandard as zstd
except ImportError:  # pragma: no cover
    zstd = None  # type: ignore[assignment]

DEFAULT_UPSTREAMS: dict[str, str] = {
    "anthropic": "https://api.anthropic.com",
    "openai": "https://api.openai.com",
    "chatgpt": "https://chatgpt.com",
}

SENSITIVE_HEADERS: frozenset[str] = frozenset(
    {
        "authorization",
        "x-api-key",
        "api-key",
        "x-openai-api-key",
        "openai-api-key",
        "anthropic-api-key",
        "cookie",
        "set-cookie",
        "proxy-authorization",
        "x-goog-api-key",
        "x-auth-token",
        "x-api-token",
        "x-session-token",
        "x-csrf-token",
        "x-codex-turn-state",
    }
)

HOP_BY_HOP_HEADERS: frozenset[str] = frozenset(
    {
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailers",
        "transfer-encoding",
        "upgrade",
        "expect",
        "host",
        "content-length",
    }
)

INTERNAL_TRACE_HEADERS: frozenset[str] = frozenset(
    {
        "x-tf-run-id",
        "x-tf-launch-id",
    }
)

REDACTED_CREDENTIAL_MARKER = "[REDACTED_CREDENTIAL]"
OPAQUE_BLOB_KEYS: tuple[str, ...] = ("encrypted_content", "signature", "thought_signature", "ciphertext")
MAX_REQUEST_BODY_BYTES = 256 * 1024 * 1024  # 256 MiB generous ceiling; rejects with 413, never truncates
MAX_INLINE_UNSUPPORTED_WIRE_BYTES = 16 * 1024 * 1024  # Spill >16 MiB unsupported-encoding SSE streams verbatim to disk
DEFAULT_REQUEST_TIMEOUT_SEC = 600.0
MIN_REQUEST_TIMEOUT_SEC = 30.0
SENSITIVE_QUERY_KEYS: frozenset[str] = frozenset(
    {"key", "api_key", "apikey", "token", "access_token", "auth", "secret", "sig", "signature"}
)
LOOPBACK_HOSTS: frozenset[str] = frozenset({"127.0.0.1", "localhost", "::1"})


def _resolve_default_request_timeout() -> float:
    raw = (os.environ.get("TF_PASSTHROUGH_TIMEOUT_SEC") or "").strip()
    if raw:
        try:
            parsed = float(raw)
            if parsed == parsed and parsed != float("inf"):
                return max(MIN_REQUEST_TIMEOUT_SEC, parsed)
        except ValueError:
            pass
    return DEFAULT_REQUEST_TIMEOUT_SEC


class _BadRequestError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


def validate_passthrough_request_headers(headers: Any) -> tuple[bool, str]:
    """Enforce loopback Host and reject browser Origin / cross-site requests on the local logger."""
    host_raw = (headers.get("Host") or "").strip()
    if host_raw:
        # Handle IPv6 [::1]:port and host:port
        if host_raw.startswith("["):
            end = host_raw.find("]")
            host_only = host_raw[1:end].lower() if end != -1 else host_raw.lower()
        else:
            host_only = host_raw.split(":", 1)[0].lower()
        if host_only not in LOOPBACK_HOSTS:
            return False, f"Forbidden Host header: {host_only}"
    origin_raw = (headers.get("Origin") or "").strip()
    if origin_raw:
        return False, "Browser Origin header is rejected on the local API pass-through logger."
    sfs = (headers.get("Sec-Fetch-Site") or "").strip().lower()
    if sfs and sfs not in ("none", "same-origin"):
        return False, f"Forbidden Sec-Fetch-Site header: {sfs}"
    return True, ""


def mask_url_credentials(url: str) -> str:
    """Mask credential-bearing query parameters in a journaled URL without altering upstream forwarding."""
    parts = urllib.parse.urlsplit(url)
    if not parts.query:
        return url
    pairs = urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
    changed = False
    masked_pairs: list[tuple[str, str]] = []
    for k, v in pairs:
        if k.lower() in SENSITIVE_QUERY_KEYS and v:
            masked_pairs.append((k, REDACTED_CREDENTIAL_MARKER))
            changed = True
        else:
            masked_pairs.append((k, v))
    if not changed:
        return url
    return urllib.parse.urlunsplit(
        (parts.scheme, parts.netloc, parts.path, urllib.parse.urlencode(masked_pairs, doseq=True), parts.fragment)
    )


def classify_upstream_endpoint(provider: str, upstream_path: str) -> dict[str, Any]:
    """Classify an upstream provider + path for honest Skydive / Codex / OpenAI / Anthropic attribution."""
    clean = (upstream_path.split("?", 1)[0] or "/").rstrip("/") or "/"
    p = (provider or "").lower()
    if p == "chatgpt" or "/backend-api/" in clean or "/realtime/sd" in clean:
        if "/backend-api/tbo/primary" in clean:
            return {"endpointClass": "skydive_tbo_primary", "skydiveRelated": True, "label": "Skydive task sync (tbo/primary)"}
        if "/conversation/voice/skydive/" in clean:
            return {"endpointClass": "skydive_feedback", "skydiveRelated": True, "label": "Skydive voice/feedback"}
        if "/realtime/sd" in clean:
            return {"endpointClass": "skydive_realtime", "skydiveRelated": True, "label": "Skydive realtime endpoint"}
        if "/backend-api/codex/responses" in clean:
            return {"endpointClass": "codex_responses", "skydiveRelated": True, "label": "Codex ChatGPT Responses"}
        if "/backend-api/wham/usage" in clean:
            return {"endpointClass": "chatgpt_wham_usage", "skydiveRelated": False, "label": "Shared ChatGPT usage (wham)"}
        return {"endpointClass": "chatgpt_backend", "skydiveRelated": False, "label": "ChatGPT backend API"}
    if p == "openai":
        if clean.endswith("/responses"):
            return {"endpointClass": "openai_responses", "skydiveRelated": True, "label": "OpenAI Responses API"}
        if clean.endswith("/chat/completions"):
            return {"endpointClass": "openai_chat_completions", "skydiveRelated": False, "label": "OpenAI Chat Completions"}
        return {"endpointClass": "openai_api", "skydiveRelated": False, "label": "OpenAI API"}
    if p == "anthropic":
        return {"endpointClass": "anthropic_messages", "skydiveRelated": False, "label": "Anthropic Messages API"}
    return {"endpointClass": f"{p or 'custom'}_api", "skydiveRelated": False, "label": f"{provider} API"}


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _sha256_bytes(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _sha256_json(obj: Any) -> str:
    encoded = json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return _sha256_bytes(encoded)


def mask_headers(headers: list[tuple[str, str]] | dict[str, str]) -> dict[str, str]:
    """Mask credential headers for storage while preserving all non-sensitive header values."""
    items = headers.items() if isinstance(headers, dict) else headers
    masked: dict[str, str] = {}
    for k, v in items:
        key = str(k)
        if key.lower() in SENSITIVE_HEADERS:
            masked[key] = REDACTED_CREDENTIAL_MARKER
        else:
            masked[key] = str(v)
    return masked


def extract_opaque_blobs(obj: Any, prefix: str = "") -> list[dict[str, Any]]:
    """Extract verbatim raw opaque provider payloads recursively without mutating obj."""
    found: list[dict[str, Any]] = []
    if isinstance(obj, dict):
        obj_type = str(obj.get("type") or "")
        for key, val in obj.items():
            path = f"{prefix}.{key}" if prefix else str(key)
            if isinstance(val, str) and val:
                is_opaque = (
                    key in OPAQUE_BLOB_KEYS
                    or key == "redacted_thinking"
                    or (key == "data" and obj_type == "redacted_thinking")
                )
                if is_opaque:
                    raw = val.encode("utf-8", "surrogatepass")
                    found.append(
                        {
                            "field": str(key),
                            "path": path,
                            "value": val,
                            "chars": len(val),
                            "byte_count": len(raw),
                            "sha256": _sha256_bytes(raw),
                        }
                    )
                    continue
            if isinstance(val, (dict, list)):
                found.extend(extract_opaque_blobs(val, path))
    elif isinstance(obj, list):
        for idx, item in enumerate(obj):
            if isinstance(item, (dict, list)):
                found.extend(extract_opaque_blobs(item, f"{prefix}[{idx}]"))
    return found


def _extract_usage_dict(obj: Any) -> dict[str, Any] | None:
    """Locate usage metadata inside Anthropic or OpenAI payloads without modifying obj."""
    if not isinstance(obj, dict):
        return None
    if isinstance(obj.get("usage"), dict) and obj["usage"]:
        return obj["usage"]
    msg = obj.get("message")
    if isinstance(msg, dict) and isinstance(msg.get("usage"), dict) and msg["usage"]:
        return msg["usage"]
    resp = obj.get("response")
    if isinstance(resp, dict) and isinstance(resp.get("usage"), dict) and resp["usage"]:
        return resp["usage"]
    return None


def _extract_thinking_text(obj: dict[str, Any]) -> tuple[bool, str]:
    """Identify provider-emitted model reasoning trace deltas and return (is_thinking, text)."""
    etype = str(obj.get("type") or "")
    # Anthropic streaming thinking delta
    if etype == "content_block_delta" and isinstance(obj.get("delta"), dict):
        delta = obj["delta"]
        dtype = str(delta.get("type") or "")
        if dtype == "thinking_delta":
            txt = delta.get("thinking")
            return True, txt if isinstance(txt, str) else ""
    if etype == "content_block_start" and isinstance(obj.get("content_block"), dict):
        cb = obj["content_block"]
        if str(cb.get("type") or "") == "thinking" and isinstance(cb.get("thinking"), str) and cb["thinking"]:
            return True, cb["thinking"]

    # OpenAI Responses API reasoning summary / reasoning text deltas
    if etype in (
        "response.reasoning_summary_text.delta",
        "response.reasoning_summary_text.done",
        "response.reasoning_text.delta",
        "response.reasoning_text.done",
    ):
        txt = obj.get("delta") if isinstance(obj.get("delta"), str) else obj.get("text")
        return True, txt if isinstance(txt, str) else ""
    if etype == "response.reasoning_summary_part.added" and isinstance(obj.get("part"), dict):
        txt = obj["part"].get("text")
        return True, txt if isinstance(txt, str) else ""

    # OpenAI Chat Completions compatible open-weight reasoning_content deltas
    choices = obj.get("choices")
    if isinstance(choices, list):
        parts: list[str] = []
        for ch in choices:
            if not isinstance(ch, dict):
                continue
            delta = ch.get("delta")
            if isinstance(delta, dict):
                rc = delta.get("reasoning_content") or delta.get("reasoning")
                if isinstance(rc, str) and rc:
                    parts.append(rc)
        if parts:
            return True, "".join(parts)

    return False, ""


def _parse_sse_frame(raw_frame: str) -> dict[str, Any]:
    """Parse one raw SSE frame delimited by a blank line."""
    sse_event: str | None = None
    sse_id: str | None = None
    data_lines: list[str] = []
    comments: list[str] = []

    for line in raw_frame.splitlines():
        if line.startswith(":"):
            comments.append(line[1:].strip())
            continue
        if ":" in line:
            field, value = line.split(":", 1)
            if value.startswith(" "):
                value = value[1:]
        else:
            field, value = line, ""
        if field == "event":
            sse_event = value
        elif field == "id":
            sse_id = value
        elif field == "data":
            data_lines.append(value)

    data_raw = "\n".join(data_lines)
    data_json: Any = None
    if data_raw and data_raw.strip() != "[DONE]":
        try:
            data_json = json.loads(data_raw)
        except json.JSONDecodeError:
            data_json = None

    return {
        "sse_event": sse_event,
        "sse_id": sse_id,
        "data_raw": data_raw,
        "data_json": data_json,
        "comments": comments,
        "raw_sse": raw_frame,
    }


def _decode_body_payload(raw_bytes: bytes) -> tuple[str | None, Any, str | None]:
    """Return (text_or_none, json_or_none, base64_if_binary)."""
    if not raw_bytes:
        return "", None, None
    try:
        text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError:
        return None, None, base64.b64encode(raw_bytes).decode("ascii")
    parsed: Any = None
    stripped = text.strip()
    if stripped and stripped[0] in ("{", "["):
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            parsed = None
    return text, parsed, None


class _StreamDecompressor:
    """Streaming decompressor supporting identity, gzip, deflate, and zstd without data loss."""

    def __init__(self, content_encoding: str) -> None:
        enc = (content_encoding or "").strip().lower()
        self.encoding = enc or "identity"
        self.unsupported = False
        self._zlib: Any = None
        self._zstd: Any = None
        if not enc or enc == "identity":
            return
        if "gzip" in enc:
            self._zlib = zlib.decompressobj(16 + zlib.MAX_WBITS)
        elif "deflate" in enc:
            self._zlib = zlib.decompressobj(zlib.MAX_WBITS)
        elif "zstd" in enc:
            if zstd is not None:
                self._zstd = zstd.ZstdDecompressor().decompressobj()
            else:
                self.unsupported = True
        else:
            self.unsupported = True

    def decompress(self, chunk: bytes) -> bytes:
        if not chunk or self.unsupported:
            return b""
        if self._zlib is not None:
            return self._zlib.decompress(chunk)
        if self._zstd is not None:
            return self._zstd.decompress(chunk)
        return chunk

    def flush(self) -> bytes:
        if self.unsupported:
            return b""
        if self._zlib is not None:
            return self._zlib.flush()
        if self._zstd is not None:
            return self._zstd.flush()
        return b""


def _decompress_full_body(raw_bytes: bytes, content_encoding: str) -> tuple[bytes, bool]:
    """Decompress a full non-streaming body. Returns (decoded_bytes, decoded_ok)."""
    enc = (content_encoding or "").strip().lower()
    if not raw_bytes or not enc or enc == "identity":
        return raw_bytes, True
    try:
        if "gzip" in enc:
            return zlib.decompress(raw_bytes, 16 + zlib.MAX_WBITS), True
        if "deflate" in enc:
            return zlib.decompress(raw_bytes), True
        if "zstd" in enc and zstd is not None:
            return zstd.ZstdDecompressor().decompress(raw_bytes), True
    except Exception:
        return raw_bytes, False
    return raw_bytes, False


class _PassthroughHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(
        self,
        server_address: tuple[str, int],
        handler_cls: type[BaseHTTPRequestHandler],
        owner: "LocalPassthroughLogger",
    ) -> None:
        self.owner = owner
        super().__init__(server_address, handler_cls)

    def handle_error(self, request: Any, client_address: Any) -> None:
        _, exc_val, _ = sys.exc_info()
        if isinstance(exc_val, (BrokenPipeError, ConnectionResetError, ConnectionAbortedError)):
            return
        super().handle_error(request, client_address)


class _PassthroughRequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:
        # Suppress default stderr noise so daemon and tests stay clean.
        return

    def _send_json(self, status: int, body: dict[str, Any]) -> None:
        raw = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(raw)
            self.wfile.flush()

    def _read_request_body(self) -> bytes:
        te = (self.headers.get("Transfer-Encoding") or "").lower()
        if "chunked" in te:
            chunks: list[bytes] = []
            total_bytes = 0
            while True:
                size_line = self.rfile.readline()
                if not size_line:
                    raise _BadRequestError(400, "Premature EOF in chunked request body")
                size_str = size_line.split(b";", 1)[0].strip()
                if not size_str:
                    continue
                try:
                    size = int(size_str, 16)
                except ValueError as exc:
                    raise _BadRequestError(400, f"Invalid chunk size: {size_str!r}") from exc
                if size < 0:
                    raise _BadRequestError(400, "Negative chunk size is not allowed")
                if size == 0:
                    # Drain trailing CRLF / trailer headers
                    while True:
                        trailer = self.rfile.readline()
                        if not trailer or trailer in (b"\r\n", b"\n"):
                            break
                    break
                total_bytes += size
                if total_bytes > MAX_REQUEST_BODY_BYTES:
                    raise _BadRequestError(413, f"Request body exceeds maximum cap ({MAX_REQUEST_BODY_BYTES} bytes)")
                data = self.rfile.read(size)
                if len(data) < size:
                    raise _BadRequestError(400, "Premature EOF reading chunk payload")
                chunks.append(data)
                # Consume trailing CRLF (or bare LF) after chunk payload without eating into the next chunk size.
                trailing = self.rfile.readline()
                if trailing not in (b"\r\n", b"\n"):
                    raise _BadRequestError(400, "Invalid chunk terminator after payload")
            return b"".join(chunks)

        cl_raw = self.headers.get("Content-Length")
        if not cl_raw:
            return b""
        try:
            length = int(cl_raw)
        except ValueError as exc:
            raise _BadRequestError(400, f"Invalid Content-Length: {cl_raw!r}") from exc
        if length < 0:
            raise _BadRequestError(400, "Negative Content-Length is not allowed")
        if length == 0:
            return b""
        if length > MAX_REQUEST_BODY_BYTES:
            raise _BadRequestError(413, f"Request body exceeds maximum cap ({MAX_REQUEST_BODY_BYTES} bytes)")
        data = self.rfile.read(length)
        if len(data) < length:
            raise _BadRequestError(400, "Premature EOF reading fixed-length request body")
        return data

    def _handle_all(self) -> None:
        owner: LocalPassthroughLogger = self.server.owner  # type: ignore[attr-defined]
        ok_hdr, err_hdr = validate_passthrough_request_headers(self.headers)
        if not ok_hdr:
            self.close_connection = True
            self._send_json(403, {"ok": False, "error": err_hdr})
            return
        if not owner._begin_request():
            self.close_connection = True
            self._send_json(503, {"ok": False, "error": "Pass-through logger is stopping"})
            return
        try:
            self._handle_all_inner(owner)
        finally:
            owner._end_request()

    def _handle_all_inner(self, owner: LocalPassthroughLogger) -> None:
        parsed_url = urllib.parse.urlsplit(self.path)
        clean_path = parsed_url.path

        if self.command in ("GET", "HEAD") and clean_path in ("/_tf/health", "/_tf/stats"):
            self._send_json(200, owner.status())
            return

        route = owner._resolve_route(clean_path, parsed_url.query)
        if route is None:
            self._send_json(404, {"ok": False, "error": f"unsupported route: {clean_path}"})
            return

        provider, upstream_base, upstream_path, run_id_q, launch_id_q = route
        run_id = (self.headers.get("X-TF-Run-Id") or run_id_q or "").strip() or None
        launch_id = (self.headers.get("X-TF-Launch-Id") or launch_id_q or "").strip() or None
        req_id = f"req_{uuid.uuid4().hex[:12]}"
        try:
            req_body = self._read_request_body()
        except _BadRequestError as exc:
            self.close_connection = True
            self._send_json(exc.status, {"ok": False, "error": exc.message})
            return
        req_headers_list = list(self.headers.items())
        req_headers_masked = mask_headers(req_headers_list)
        req_text, req_json, req_b64 = _decode_body_payload(req_body)

        upstream_parsed = urllib.parse.urlsplit(upstream_base)
        upstream_scheme = (upstream_parsed.scheme or "https").lower()
        if upstream_scheme not in ("http", "https"):
            self._send_json(400, {"ok": False, "error": f"unsupported upstream scheme: {upstream_scheme}"})
            return

        upstream_base_path = upstream_parsed.path.rstrip("/")
        target_path = f"{upstream_base_path}{upstream_path}" if upstream_base_path else upstream_path
        if not target_path.startswith("/"):
            target_path = "/" + target_path
        full_upstream_url = f"{upstream_scheme}://{upstream_parsed.netloc}{target_path}"
        journal_upstream_url = mask_url_credentials(full_upstream_url)
        ep_info = classify_upstream_endpoint(provider, target_path)

        # Capture full request body immediately before waiting on upstream response.
        req_payload: dict[str, Any] = {
            "method": self.command,
            "path": clean_path,
            "upstream_url": journal_upstream_url,
            "endpoint_class": ep_info["endpointClass"],
            "skydive_related": bool(ep_info["skydiveRelated"]),
            "headers": req_headers_masked,
            "body_bytes": len(req_body),
            "raw_body_sha256": _sha256_bytes(req_body),
            "body_json": req_json,
        }
        if req_json is None and req_text is not None:
            req_payload["body_raw"] = req_text
        if req_b64 is not None:
            req_payload["body_base64"] = req_b64
        req_opaque = extract_opaque_blobs(req_json) if req_json is not None else []
        owner._record_endpoint_match(ep_info["endpointClass"], bool(ep_info["skydiveRelated"]))
        owner._append_event(
            provider=provider,
            kind="request",
            payload=req_payload,
            run_id=run_id,
            launch_id=launch_id,
            request_id=req_id,
            opaque_blobs=req_opaque,
            bytes_delta=len(req_body),
            fsync=True,
        )

        # Build clean upstream headers (forwarding real credentials intact, stripping hop-by-hop and internal trace tags).
        forward_headers: dict[str, str] = {}
        for k, v in req_headers_list:
            kl = k.lower()
            if kl in HOP_BY_HOP_HEADERS or kl in INTERNAL_TRACE_HEADERS:
                continue
            forward_headers[k] = v
        forward_headers["Host"] = upstream_parsed.netloc
        if req_body or self.command in ("POST", "PUT", "PATCH"):
            forward_headers["Content-Length"] = str(len(req_body))

        t0 = time.monotonic()
        conn: http.client.HTTPConnection | None = None
        sse_events_in_req = 0
        resp_bytes_total = 0
        sse_buffer = ""
        signature_accumulators: dict[int, list[str]] = {}
        thinking_chars_seen = 0
        text_chars_seen = 0
        headers_sent_to_client = False
        use_chunked_downstream = False
        is_sse = False
        raw_unsupported_spill_path: Path | None = None
        raw_unsupported_spill_fh: Any = None

        try:
            host = upstream_parsed.hostname or ""
            port = upstream_parsed.port
            if upstream_scheme == "https":
                # Keep standard system TLS certificate & hostname verification strictly intact,
                # honoring configured HTTPS_PROXY via standard CONNECT tunneling when present.
                tls_ctx = ssl.create_default_context()
                proxy_url = urllib.request.getproxies().get("https")
                if proxy_url and not urllib.request.proxy_bypass(host):
                    pp = urllib.parse.urlsplit(proxy_url)
                    conn = http.client.HTTPSConnection(
                        pp.hostname or "127.0.0.1",
                        port=pp.port or 8080,
                        timeout=owner.request_timeout,
                        context=tls_ctx,
                    )
                    conn.set_tunnel(host, port or 443)
                else:
                    conn = http.client.HTTPSConnection(
                        host,
                        port=port or 443,
                        timeout=owner.request_timeout,
                        context=tls_ctx,
                    )
            else:
                conn = http.client.HTTPConnection(
                    host,
                    port=port or 80,
                    timeout=owner.request_timeout,
                )

            conn.request(self.command, target_path, body=req_body if req_body else None, headers=forward_headers)
            upstream_resp = conn.getresponse()

            resp_status = upstream_resp.status
            resp_reason = upstream_resp.reason
            resp_headers_list = upstream_resp.getheaders()
            resp_headers_masked = mask_headers(resp_headers_list)
            content_type = (upstream_resp.getheader("Content-Type") or "").lower()
            content_encoding = (upstream_resp.getheader("Content-Encoding") or "").lower()
            upstream_cl = upstream_resp.getheader("Content-Length")
            req_accept = (self.headers.get("Accept") or "").lower()
            no_body_response = (
                self.command == "HEAD"
                or resp_status in (204, 304)
                or (100 <= resp_status < 200)
            )
            is_sse = (not no_body_response) and (
                "text/event-stream" in content_type
                or (
                    resp_status == 200
                    and not content_type
                    and (
                        "text/event-stream" in req_accept
                        or (isinstance(req_json, dict) and req_json.get("stream") is True)
                    )
                )
            )

            client_is_http11 = self.request_version >= "HTTP/1.1"
            use_chunked_downstream = (not no_body_response) and client_is_http11 and (upstream_cl is None or is_sse)

            self.send_response(resp_status, resp_reason)
            for hk, hv in resp_headers_list:
                hkl = hk.lower()
                if hkl in HOP_BY_HOP_HEADERS:
                    continue
                self.send_header(hk, hv)

            if no_body_response:
                if (self.command == "HEAD" or resp_status == 304) and upstream_cl is not None:
                    self.send_header("Content-Length", upstream_cl)
            elif use_chunked_downstream:
                self.send_header("Transfer-Encoding", "chunked")
            elif upstream_cl is not None:
                self.send_header("Content-Length", upstream_cl)
            else:
                self.send_header("Connection", "close")
                self.close_connection = True
            self.end_headers()
            headers_sent_to_client = True

            if no_body_response:
                owner._append_event(
                    provider=provider,
                    kind="response_done",
                    payload={
                        "status": resp_status,
                        "reason": resp_reason,
                        "headers": resp_headers_masked,
                        "response_bytes": 0,
                        "sse_events_count": 0,
                        "duration_ms": round((time.monotonic() - t0) * 1000.0, 2),
                    },
                    run_id=run_id,
                    launch_id=launch_id,
                    request_id=req_id,
                    fsync=True,
                )
                return

            def write_downstream(chunk: bytes) -> None:
                if not chunk:
                    return
                if use_chunked_downstream:
                    self.wfile.write(f"{len(chunk):x}\r\n".encode("ascii"))
                    self.wfile.write(chunk)
                    self.wfile.write(b"\r\n")
                else:
                    self.wfile.write(chunk)
                self.wfile.flush()

            def emit_sse_frame(raw_frame: str) -> None:
                nonlocal sse_events_in_req, thinking_chars_seen, text_chars_seen
                if not raw_frame.strip():
                    return
                sse_events_in_req += 1
                parsed = _parse_sse_frame(raw_frame)
                data_json = parsed["data_json"]
                opaque = extract_opaque_blobs(data_json) if isinstance(data_json, (dict, list)) else []
                usage = _extract_usage_dict(data_json) if isinstance(data_json, dict) else None
                is_thinking, thinking_txt = (
                    _extract_thinking_text(data_json) if isinstance(data_json, dict) else (False, "")
                )

                # Accumulate multi-chunk Anthropic signature_delta blocks while also recording each chunk verbatim.
                assembled_sig: dict[str, Any] | None = None
                if isinstance(data_json, dict):
                    dtype_outer = str(data_json.get("type") or "")
                    idx_val = int(data_json.get("index") or 0)
                    if dtype_outer == "content_block_delta" and isinstance(data_json.get("delta"), dict):
                        d_obj = data_json["delta"]
                        if str(d_obj.get("type") or "") == "signature_delta" and isinstance(d_obj.get("signature"), str):
                            signature_accumulators.setdefault(idx_val, []).append(d_obj["signature"])
                        elif str(d_obj.get("type") or "") == "text_delta" and isinstance(d_obj.get("text"), str):
                            text_chars_seen += len(d_obj["text"])
                    elif dtype_outer == "content_block_stop" and idx_val in signature_accumulators:
                        full_sig = "".join(signature_accumulators.pop(idx_val))
                        if full_sig:
                            raw_sig_bytes = full_sig.encode("utf-8", "surrogatepass")
                            assembled_sig = {
                                "field": "signature",
                                "path": f"content_block[{idx_val}].signature",
                                "value": full_sig,
                                "chars": len(full_sig),
                                "byte_count": len(raw_sig_bytes),
                                "sha256": _sha256_bytes(raw_sig_bytes),
                                "assembled": True,
                            }
                    elif dtype_outer == "response.output_text.delta" and isinstance(data_json.get("delta"), str):
                        text_chars_seen += len(data_json["delta"])

                if is_thinking:
                    thinking_chars_seen += len(thinking_txt)

                frame_payload: dict[str, Any] = {
                    "sse_event": parsed["sse_event"],
                    "sse_id": parsed["sse_id"],
                    "data_raw": parsed["data_raw"],
                    "data_json": data_json,
                    "raw_sse": parsed["raw_sse"],
                }

                if opaque:
                    owner._append_event(
                        provider=provider,
                        kind="opaque_blob",
                        payload=frame_payload,
                        text=thinking_txt if is_thinking else None,
                        run_id=run_id,
                        launch_id=launch_id,
                        request_id=req_id,
                        opaque_blobs=opaque,
                        is_sse=True,
                        fsync=True,
                    )
                    if usage is not None:
                        owner._append_event(
                            provider=provider,
                            kind="usage",
                            payload={"usage": usage, "sse_event": parsed["sse_event"], "data_json": data_json},
                            run_id=run_id,
                            launch_id=launch_id,
                            request_id=req_id,
                            is_sse=False,
                        )
                elif assembled_sig is not None:
                    owner._append_event(
                        provider=provider,
                        kind="opaque_blob",
                        payload={**frame_payload, "assembled_signature": True},
                        run_id=run_id,
                        launch_id=launch_id,
                        request_id=req_id,
                        opaque_blobs=[assembled_sig],
                        is_sse=True,
                        fsync=True,
                    )
                elif is_thinking:
                    owner._append_event(
                        provider=provider,
                        kind="thinking_delta",
                        payload=frame_payload,
                        text=thinking_txt,
                        run_id=run_id,
                        launch_id=launch_id,
                        request_id=req_id,
                        is_sse=True,
                    )
                elif usage is not None:
                    owner._append_event(
                        provider=provider,
                        kind="usage",
                        payload={**frame_payload, "usage": usage},
                        run_id=run_id,
                        launch_id=launch_id,
                        request_id=req_id,
                        is_sse=True,
                    )
                else:
                    owner._append_event(
                        provider=provider,
                        kind="sse_delta",
                        payload=frame_payload,
                        run_id=run_id,
                        launch_id=launch_id,
                        request_id=req_id,
                        is_sse=True,
                    )

            if is_sse:
                # Stream SSE chunk-by-chunk: forward downstream immediately, then record verbatim.
                decompressor = _StreamDecompressor(content_encoding)
                wire_hasher = hashlib.sha256()
                raw_unsupported_chunks: list[bytes] = []
                raw_unsupported_bytes = 0
                utf8_pending = b""
                while True:
                    chunk = upstream_resp.read1(4096)
                    if not chunk:
                        break
                    resp_bytes_total += len(chunk)
                    wire_hasher.update(chunk)
                    owner._add_bytes(len(chunk))

                    # Forward raw wire chunk to downstream client BEFORE local JSON/lock/disk work.
                    downstream_exc: BaseException | None = None
                    try:
                        write_downstream(chunk)
                    except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError) as exc:
                        downstream_exc = exc

                    if decompressor.unsupported:
                        if raw_unsupported_spill_fh is not None:
                            raw_unsupported_spill_fh.write(chunk)
                        else:
                            raw_unsupported_bytes += len(chunk)
                            if raw_unsupported_bytes > MAX_INLINE_UNSUPPORTED_WIRE_BYTES:
                                raw_unsupported_spill_path = owner.journal_dir / f"{req_id}.wire.bin"
                                owner.journal_dir.mkdir(parents=True, exist_ok=True)
                                fd = os.open(
                                    str(raw_unsupported_spill_path),
                                    os.O_WRONLY | os.O_CREAT | os.O_TRUNC,
                                    0o600,
                                )
                                raw_unsupported_spill_fh = os.fdopen(fd, "wb")
                                for prev in raw_unsupported_chunks:
                                    raw_unsupported_spill_fh.write(prev)
                                raw_unsupported_chunks.clear()
                                raw_unsupported_spill_fh.write(chunk)
                            else:
                                raw_unsupported_chunks.append(chunk)
                    else:
                        decoded_bytes = decompressor.decompress(chunk)
                        combined = utf8_pending + decoded_bytes
                        # Decode complete UTF-8 characters; keep incomplete trailing multi-byte sequence for next chunk.
                        decoded_str = ""
                        cut = len(combined)
                        while cut > max(0, len(combined) - 4):
                            try:
                                decoded_str = combined[:cut].decode("utf-8")
                                utf8_pending = combined[cut:]
                                break
                            except UnicodeDecodeError:
                                cut -= 1
                        else:
                            decoded_str = combined.decode("utf-8", errors="replace")
                            utf8_pending = b""

                        sse_buffer += decoded_str.replace("\r\n", "\n")
                        while "\n\n" in sse_buffer:
                            frame_str, sse_buffer = sse_buffer.split("\n\n", 1)
                            emit_sse_frame(frame_str)

                    if downstream_exc is not None:
                        raise downstream_exc

                if not decompressor.unsupported:
                    tail = decompressor.flush()
                    if tail or utf8_pending:
                        sse_buffer += (utf8_pending + tail).decode("utf-8", errors="replace").replace("\r\n", "\n")
                        utf8_pending = b""

                    while "\n\n" in sse_buffer:
                        frame_str, sse_buffer = sse_buffer.split("\n\n", 1)
                        emit_sse_frame(frame_str)
                    if sse_buffer.strip():
                        emit_sse_frame(sse_buffer)
                        sse_buffer = ""

                # Flush any remaining accumulated signature deltas if stream closed without content_block_stop.
                for idx_val, parts in sorted(signature_accumulators.items()):
                    full_sig = "".join(parts)
                    if full_sig:
                        raw_sig = full_sig.encode("utf-8", "surrogatepass")
                        owner._append_event(
                            provider=provider,
                            kind="opaque_blob",
                            payload={"assembled_signature": True, "index": idx_val, "partial_close": True},
                            run_id=run_id,
                            launch_id=launch_id,
                            request_id=req_id,
                            opaque_blobs=[
                                {
                                    "field": "signature",
                                    "path": f"content_block[{idx_val}].signature",
                                    "value": full_sig,
                                    "chars": len(full_sig),
                                    "byte_count": len(raw_sig),
                                    "sha256": _sha256_bytes(raw_sig),
                                    "assembled": True,
                                }
                            ],
                            fsync=True,
                        )
                signature_accumulators.clear()

                if use_chunked_downstream:
                    self.wfile.write(b"0\r\n\r\n")
                    self.wfile.flush()

                sse_done_payload: dict[str, Any] = {
                    "status": resp_status,
                    "reason": resp_reason,
                    "headers": resp_headers_masked,
                    "response_bytes": resp_bytes_total,
                    "raw_wire_sha256": wire_hasher.hexdigest(),
                    "raw_wire_encoding": decompressor.encoding,
                    "sse_events_count": sse_events_in_req,
                    "thinking_chars": thinking_chars_seen,
                    "text_chars": text_chars_seen,
                    "duration_ms": round((time.monotonic() - t0) * 1000.0, 2),
                }
                if raw_unsupported_spill_fh is not None:
                    raw_unsupported_spill_fh.flush()
                    os.fsync(raw_unsupported_spill_fh.fileno())
                    raw_unsupported_spill_fh.close()
                    raw_unsupported_spill_fh = None

                if decompressor.unsupported:
                    sse_done_payload["decode_skipped_encoding"] = decompressor.encoding
                    if raw_unsupported_spill_path is not None:
                        sse_done_payload["raw_wire_file"] = str(raw_unsupported_spill_path)
                        sse_done_payload["raw_wire_bytes"] = resp_bytes_total
                    else:
                        sse_done_payload["raw_wire_base64"] = base64.b64encode(
                            b"".join(raw_unsupported_chunks)
                        ).decode("ascii")

                owner._append_event(
                    provider=provider,
                    kind="response_done",
                    payload=sse_done_payload,
                    run_id=run_id,
                    launch_id=launch_id,
                    request_id=req_id,
                    fsync=True,
                )
            else:
                # Non-streaming response: stream bytes downstream while capturing full body verbatim.
                raw_chunks: list[bytes] = []
                while True:
                    chunk = upstream_resp.read1(16384)
                    if not chunk:
                        break
                    resp_bytes_total += len(chunk)
                    owner._add_bytes(len(chunk))
                    raw_chunks.append(chunk)
                    write_downstream(chunk)

                if use_chunked_downstream:
                    self.wfile.write(b"0\r\n\r\n")
                    self.wfile.flush()

                full_body = b"".join(raw_chunks)
                capture_body, decoded_ok = _decompress_full_body(full_body, content_encoding)
                if decoded_ok:
                    resp_text, resp_json, resp_b64 = _decode_body_payload(capture_body)
                else:
                    resp_text, resp_json, resp_b64 = None, None, base64.b64encode(full_body).decode("ascii")
                resp_opaque = extract_opaque_blobs(resp_json) if isinstance(resp_json, (dict, list)) else []
                resp_usage = _extract_usage_dict(resp_json) if isinstance(resp_json, dict) else None

                if resp_opaque:
                    owner._append_event(
                        provider=provider,
                        kind="opaque_blob",
                        payload={"status": resp_status, "body_json": resp_json},
                        run_id=run_id,
                        launch_id=launch_id,
                        request_id=req_id,
                        opaque_blobs=resp_opaque,
                        fsync=True,
                    )
                if resp_usage is not None:
                    owner._append_event(
                        provider=provider,
                        kind="usage",
                        payload={"status": resp_status, "usage": resp_usage},
                        run_id=run_id,
                        launch_id=launch_id,
                        request_id=req_id,
                    )

                done_payload: dict[str, Any] = {
                    "status": resp_status,
                    "reason": resp_reason,
                    "headers": resp_headers_masked,
                    "response_bytes": resp_bytes_total,
                    "raw_wire_sha256": _sha256_bytes(full_body),
                    "raw_wire_encoding": (content_encoding or "identity"),
                    "sse_events_count": 0,
                    "body_json": resp_json,
                    "duration_ms": round((time.monotonic() - t0) * 1000.0, 2),
                }
                if resp_json is None and resp_text is not None:
                    done_payload["body_raw"] = resp_text
                if not decoded_ok:
                    done_payload["decode_skipped_encoding"] = content_encoding
                if resp_b64 is not None:
                    done_payload["body_base64"] = resp_b64
                owner._append_event(
                    provider=provider,
                    kind="response_done",
                    payload=done_payload,
                    run_id=run_id,
                    launch_id=launch_id,
                    request_id=req_id,
                    fsync=True,
                )

        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, TimeoutError, socket.timeout, http.client.HTTPException, OSError) as exc:
            if isinstance(exc, http.client.IncompleteRead) and exc.partial:
                resp_bytes_total += len(exc.partial)
                owner._add_bytes(len(exc.partial))
                if is_sse:
                    sse_buffer += exc.partial.decode("utf-8", errors="replace").replace("\r\n", "\n")
            # Flush any buffered partial SSE frame received before disconnect/timeout.
            if sse_buffer.strip():
                try:
                    parsed_tail = _parse_sse_frame(sse_buffer)
                    opaque_tail = (
                        extract_opaque_blobs(parsed_tail["data_json"])
                        if isinstance(parsed_tail["data_json"], (dict, list))
                        else []
                    )
                    if opaque_tail:
                        owner._append_event(
                            provider=provider,
                            kind="opaque_blob",
                            payload={**parsed_tail, "partial_tail": True},
                            run_id=run_id,
                            launch_id=launch_id,
                            request_id=req_id,
                            opaque_blobs=opaque_tail,
                            is_sse=True,
                            fsync=True,
                        )
                except Exception:
                    pass

            interrupted_payload: dict[str, Any] = {
                "reason": f"{type(exc).__name__}: {exc}",
                "is_sse": is_sse,
                "bytes_received": resp_bytes_total,
                "sse_events_received": sse_events_in_req,
                "thinking_chars_received": thinking_chars_seen,
                "text_chars_received": text_chars_seen,
                "partial_buffer": sse_buffer,
                "duration_ms": round((time.monotonic() - t0) * 1000.0, 2),
            }
            if raw_unsupported_spill_path is not None:
                interrupted_payload["raw_wire_file"] = str(raw_unsupported_spill_path)
            owner._append_event(
                provider=provider,
                kind="stream_interrupted",
                payload=interrupted_payload,
                run_id=run_id,
                launch_id=launch_id,
                request_id=req_id,
                fsync=True,
            )
            self.close_connection = True
            if not headers_sent_to_client:
                try:
                    self._send_json(502, {"ok": False, "error": f"upstream error: {type(exc).__name__}: {exc}"})
                except OSError:
                    pass
        finally:
            if raw_unsupported_spill_fh is not None:
                try:
                    raw_unsupported_spill_fh.flush()
                    os.fsync(raw_unsupported_spill_fh.fileno())
                    raw_unsupported_spill_fh.close()
                except Exception:
                    pass
                raw_unsupported_spill_fh = None
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

    def do_GET(self) -> None:
        self._handle_all()

    def do_POST(self) -> None:
        self._handle_all()

    def do_PUT(self) -> None:
        self._handle_all()

    def do_PATCH(self) -> None:
        self._handle_all()

    def do_DELETE(self) -> None:
        self._handle_all()

    def do_OPTIONS(self) -> None:
        self._handle_all()

    def do_HEAD(self) -> None:
        self._handle_all()


class LocalPassthroughLogger:
    """Loopback 127.0.0.1 local API pass-through logger with durable JSONL journaling."""

    def __init__(
        self,
        host: str = "127.0.0.1",
        port: int = 0,
        journal_dir: Path | str | None = None,
        *,
        upstream_overrides: dict[str, str] | None = None,
        custom_upstreams: dict[str, str] | None = None,
        request_timeout: float | None = None,
        journal_filename: str = "passthrough.jsonl",
    ) -> None:
        if host != "127.0.0.1":
            raise ValueError(f"LocalPassthroughLogger strictly binds to loopback 127.0.0.1 (got {host!r})")
        self.host = host
        self._requested_port = int(port)
        self.port = int(port)
        self.request_timeout = (
            float(request_timeout) if request_timeout is not None else _resolve_default_request_timeout()
        )

        self._upstreams: dict[str, str] = dict(DEFAULT_UPSTREAMS)
        if upstream_overrides:
            for k, v in upstream_overrides.items():
                self._upstreams[str(k)] = str(v).rstrip("/")
        self._custom_upstreams: dict[str, str] = {}
        if custom_upstreams:
            for k, v in custom_upstreams.items():
                self._custom_upstreams[str(k)] = str(v).rstrip("/")

        if journal_dir is None:
            self._owned_tmpdir = tempfile.TemporaryDirectory(prefix="tf_passthrough_")
            self.journal_dir = Path(self._owned_tmpdir.name)
        else:
            self._owned_tmpdir = None
            self.journal_dir = Path(journal_dir).expanduser().resolve()
            self.journal_dir.mkdir(parents=True, exist_ok=True)
            try:
                os.chmod(self.journal_dir, 0o700)
            except OSError:
                pass

        candidate_journal = self.journal_dir / journal_filename
        # If an earlier shutdown sealed the journal read-only (0400/0444), allocate a fresh writable segment
        # so restart succeeds cleanly without touching or unsealing the immutable prior segment.
        if candidate_journal.is_file():
            try:
                mode = candidate_journal.stat().st_mode & 0o777
                if (mode & 0o222) == 0:
                    stem = candidate_journal.stem
                    suffix = candidate_journal.suffix or ".jsonl"
                    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
                    candidate_journal = self.journal_dir / f"{stem}_{stamp}_{uuid.uuid4().hex[:6]}{suffix}"
            except OSError:
                pass
        self.journal_path = candidate_journal

        self._lock = threading.Lock()
        self._drain_cond = threading.Condition(self._lock)
        self._active_requests = 0
        self._draining = False
        self._server: _PassthroughHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._running = False
        self._sealed = False
        self._start_mono = time.monotonic()

        self._seq = 0
        self._total_events = 0
        self._journal_bytes = 0
        self._requests_captured = 0
        self._sse_events_captured = 0
        self._opaque_blobs_preserved = 0
        self._bytes_captured = 0
        self._skydive_matches_captured = 0
        self._last_skydive_match_utc: str | None = None
        self._endpoint_counts: dict[str, int] = {}
        self._max_in_memory_events = 4000
        self._events: collections.deque[dict[str, Any]] = collections.deque(maxlen=self._max_in_memory_events)
        self._journal_fh: Any = None

        # Resume monotonic counters cleanly if appending to an existing unsealed journal.
        if self.journal_path.is_file() and self.journal_path.stat().st_size > 0:
            self._load_existing_journal()

    def _load_existing_journal(self) -> None:
        raw_bytes = self.journal_path.read_bytes()
        self._journal_bytes = len(raw_bytes)
        for line in raw_bytes.decode("utf-8", errors="replace").splitlines():
            if not line.strip():
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(rec, dict):
                continue
            self._events.append(rec)
            self._total_events += 1
            seq_val = int(rec.get("seq") or 0)
            if seq_val > self._seq:
                self._seq = seq_val
            if rec.get("kind") == "request":
                self._requests_captured += 1
                pl = rec.get("payload") or {}
                if isinstance(pl, dict):
                    ep_cls = pl.get("endpoint_class")
                    if ep_cls:
                        self._endpoint_counts[str(ep_cls)] = self._endpoint_counts.get(str(ep_cls), 0) + 1
                    if pl.get("skydive_related"):
                        self._skydive_matches_captured += 1
                        if rec.get("ts_utc"):
                            self._last_skydive_match_utc = str(rec["ts_utc"])
            if rec.get("is_sse"):
                self._sse_events_captured += 1
            blobs = rec.get("opaque_blobs")
            if isinstance(blobs, list):
                self._opaque_blobs_preserved += len(blobs)

    def _begin_request(self) -> bool:
        with self._lock:
            if self._draining:
                return False
            self._active_requests += 1
            return True

    def _end_request(self) -> None:
        with self._lock:
            self._active_requests = max(0, self._active_requests - 1)
            if self._active_requests == 0:
                self._drain_cond.notify_all()

    def _record_endpoint_match(self, endpoint_class: str, skydive_related: bool) -> None:
        with self._lock:
            self._endpoint_counts[endpoint_class] = self._endpoint_counts.get(endpoint_class, 0) + 1
            if skydive_related:
                self._skydive_matches_captured += 1
                self._last_skydive_match_utc = _utc_now_iso()

    def _ensure_journal_open(self) -> Any:
        if self._sealed:
            raise RuntimeError(f"Journal is sealed read-only: {self.journal_path}")
        if self._journal_fh is None:
            self.journal_path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(str(self.journal_path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            self._journal_fh = os.fdopen(fd, "ab")
            self._journal_bytes = self._journal_fh.tell()
        return self._journal_fh

    def _resolve_route(
        self,
        clean_path: str,
        raw_query: str,
    ) -> tuple[str, str, str, str | None, str | None] | None:
        qs_pairs = urllib.parse.parse_qsl(raw_query, keep_blank_values=True)
        run_id_q: str | None = None
        launch_id_q: str | None = None
        fwd_pairs: list[tuple[str, str]] = []
        for k, v in qs_pairs:
            if k == "tf_run_id":
                run_id_q = v
                continue
            if k == "tf_launch_id":
                launch_id_q = v
                continue
            if k == "run_id" and run_id_q is None:
                run_id_q = v
            if k == "launch_id" and launch_id_q is None:
                launch_id_q = v
            fwd_pairs.append((k, v))
        fwd_query = urllib.parse.urlencode(fwd_pairs, doseq=True)

        def _attach_query(path_part: str) -> str:
            normalized = path_part if path_part.startswith("/") else "/" + path_part
            return f"{normalized}?{fwd_query}" if fwd_query else normalized

        # Optional path-encoded attribution prefix:
        #   /run/<run_id>/launch/<launch_id>/(anthropic|openai|custom/<name>)/...
        #   /run/<run_id>/(anthropic|openai|custom/<name>)/...
        route_path = clean_path
        if route_path.startswith("/run/"):
            segs = route_path.split("/")
            # segs[0] == "", segs[1] == "run", segs[2] == <run_id>
            if len(segs) >= 4 and segs[2]:
                path_run = urllib.parse.unquote(segs[2]).strip()
                if path_run and run_id_q is None:
                    run_id_q = path_run
                rest_idx = 3
                if len(segs) >= 6 and segs[3] == "launch" and segs[4]:
                    path_launch = urllib.parse.unquote(segs[4]).strip()
                    if path_launch and launch_id_q is None:
                        launch_id_q = path_launch
                    rest_idx = 5
                route_path = "/" + "/".join(segs[rest_idx:])

        if route_path == "/anthropic" or route_path.startswith("/anthropic/"):
            rest = route_path[len("/anthropic") :] or "/"
            return "anthropic", self._upstreams["anthropic"], _attach_query(rest), run_id_q, launch_id_q

        if route_path == "/openai" or route_path.startswith("/openai/"):
            rest = route_path[len("/openai") :] or "/"
            return "openai", self._upstreams["openai"], _attach_query(rest), run_id_q, launch_id_q

        if route_path == "/chatgpt" or route_path.startswith("/chatgpt/"):
            rest = route_path[len("/chatgpt") :] or "/"
            return "chatgpt", self._upstreams["chatgpt"], _attach_query(rest), run_id_q, launch_id_q

        if route_path.startswith("/custom/"):
            remainder = route_path[len("/custom/") :]
            if "/" in remainder:
                name, rest = remainder.split("/", 1)
                rest = "/" + rest
            else:
                name, rest = remainder, "/"
            upstream = (
                self._custom_upstreams.get(name)
                or self._upstreams.get(f"custom/{name}")
                or self._upstreams.get(name)
            )
            if not upstream:
                return None
            return f"custom:{name}", upstream, _attach_query(rest), run_id_q, launch_id_q

        return None

    def scoped_base_url(self, run_id: str, launch_id: str | None = None) -> str:
        """Return a path-scoped loopback base URL that tags every request with run_id and launch_id."""
        with self._lock:
            port = self.port
            host = self.host
        base = f"http://{host}:{port}"
        enc_run = urllib.parse.quote(str(run_id).strip(), safe="")
        if launch_id:
            enc_launch = urllib.parse.quote(str(launch_id).strip(), safe="")
            return f"{base}/run/{enc_run}/launch/{enc_launch}"
        return f"{base}/run/{enc_run}"

    def _add_bytes(self, n: int) -> None:
        with self._lock:
            self._bytes_captured += int(n)

    def _append_event(
        self,
        *,
        provider: str,
        kind: str,
        payload: dict[str, Any],
        run_id: str | None = None,
        launch_id: str | None = None,
        request_id: str | None = None,
        text: str | None = None,
        opaque_blobs: list[dict[str, Any]] | None = None,
        is_sse: bool = False,
        bytes_delta: int = 0,
        fsync: bool = False,
    ) -> dict[str, Any]:
        # Compute payload digest outside the write lock to avoid blocking concurrent streams.
        payload_sha256 = _sha256_json(payload)
        with self._lock:
            if self._sealed:
                raise RuntimeError(f"Cannot append to sealed journal: {self.journal_path}")
            fh = self._ensure_journal_open()
            self._seq += 1
            seq = self._seq
            byte_offset = self._journal_bytes
            ts_utc = _utc_now_iso()
            arrival_ms = round((time.monotonic() - self._start_mono) * 1000.0, 3)

            record: dict[str, Any] = {
                "seq": seq,
                "ts_utc": ts_utc,
                "arrival_ms": arrival_ms,
                "run_id": run_id,
                "launch_id": launch_id,
                "request_id": request_id,
                "provider": provider,
                "kind": kind,
                "sha256": payload_sha256,
                "byte_offset": byte_offset,
                "payload": payload,
            }
            if is_sse:
                record["is_sse"] = True
            if text is not None:
                record["text"] = text
            if opaque_blobs:
                record["opaque_blobs"] = opaque_blobs

            line_bytes = (json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
            fh.write(line_bytes)
            fh.flush()
            if fsync:
                os.fsync(fh.fileno())
            self._journal_bytes += len(line_bytes)

            if kind == "request":
                self._requests_captured += 1
            if is_sse:
                self._sse_events_captured += 1
            if opaque_blobs:
                self._opaque_blobs_preserved += len(opaque_blobs)
            if bytes_delta:
                self._bytes_captured += int(bytes_delta)

            self._events.append(record)
            self._total_events += 1
            return record

    def start(self) -> dict[str, Any]:
        """Start the loopback 127.0.0.1 HTTP pass-through server."""
        if self.host != "127.0.0.1":
            raise ValueError(f"LocalPassthroughLogger strictly binds to 127.0.0.1 (got {self.host!r})")
        with self._lock:
            if self._running and self._server is not None:
                return self._status_unlocked()
            if self._sealed:
                # Restarting after seal allocates a fresh writable segment
                stem = self.journal_path.stem.split("_20")[0]
                suffix = self.journal_path.suffix or ".jsonl"
                stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
                self.journal_path = self.journal_dir / f"{stem}_{stamp}_{uuid.uuid4().hex[:6]}{suffix}"
                self._sealed = False
                self._journal_fh = None
                self._journal_bytes = 0
            self._draining = False
            self._start_mono = time.monotonic()
            server = _PassthroughHTTPServer((self.host, self._requested_port), _PassthroughRequestHandler, self)
            self._server = server
            self.port = int(server.server_address[1])
            self._running = True
            thread = threading.Thread(
                target=server.serve_forever,
                kwargs={"poll_interval": 0.1},
                name=f"tf-passthrough-{self.port}",
                daemon=True,
            )
            self._thread = thread
            thread.start()
            return self._status_unlocked()

    def stop(self) -> None:
        """Stop the HTTP server, drain active requests, and flush/close the journal handle cleanly."""
        with self._lock:
            server = self._server
            thread = self._thread
            self._draining = True
            self._running = False
            self._server = None
            self._thread = None
        if server is not None:
            try:
                server.shutdown()
            except Exception:
                pass
            try:
                server.server_close()
            except Exception:
                pass
        if thread is not None and thread.is_alive():
            thread.join(timeout=5.0)
        with self._lock:
            deadline = time.monotonic() + 5.0
            while self._active_requests > 0:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    break
                self._drain_cond.wait(timeout=rem)
            if self._journal_fh is not None:
                try:
                    self._journal_fh.flush()
                    os.fsync(self._journal_fh.fileno())
                except Exception:
                    pass
                try:
                    self._journal_fh.close()
                except Exception:
                    pass
                self._journal_fh = None

    def _status_unlocked(self) -> dict[str, Any]:
        base_url = f"http://{self.host}:{self.port}" if self.port else f"http://{self.host}:0"
        return {
            "ok": True,
            "running": self._running,
            "host": self.host,
            "port": self.port,
            "baseUrl": base_url,
            "anthropicBaseUrl": f"{base_url}/anthropic",
            "openaiBaseUrl": f"{base_url}/openai/v1",
            "chatgptBaseUrl": f"{base_url}/chatgpt",
            "requestsCaptured": self._requests_captured,
            "sseEventsCaptured": self._sse_events_captured,
            "opaqueBlobsPreserved": self._opaque_blobs_preserved,
            "bytesCaptured": self._bytes_captured,
            "skydiveMatchesCaptured": self._skydive_matches_captured,
            "lastSkydiveMatchUtc": self._last_skydive_match_utc,
            "endpointCounts": dict(self._endpoint_counts),
            "journalPath": str(self.journal_path),
            "sealed": self._sealed,
            "lastSeq": self._seq,
            "requestTimeoutSec": self.request_timeout,
            "tlsVerificationIntact": True,
        }

    def status(self) -> dict[str, Any]:
        """Return live capture counters, loopback endpoints, and journal path."""
        with self._lock:
            return self._status_unlocked()

    def events_since(self, since_seq: int = 0, run_id: str | None = None) -> list[dict[str, Any]]:
        """Return captured journal records with seq > since_seq, falling back to disk if evicted from RAM."""
        floor = int(since_seq)
        with self._lock:
            oldest_mem_seq = int(self._events[0].get("seq") or 0) if self._events else 0
            need_disk = bool(self._total_events > len(self._events) and floor < (oldest_mem_seq - 1))
            if not need_disk:
                out: list[dict[str, Any]] = []
                for ev in self._events:
                    if int(ev.get("seq") or 0) <= floor:
                        continue
                    if run_id is not None and ev.get("run_id") != run_id:
                        continue
                    out.append(ev)
                return out
            jpath = self.journal_path
        if not jpath.is_file():
            return []
        out_disk: list[dict[str, Any]] = []
        with jpath.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if not line.strip():
                    continue
                try:
                    ev = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(ev, dict):
                    continue
                if int(ev.get("seq") or 0) <= floor:
                    continue
                if run_id is not None and ev.get("run_id") != run_id:
                    continue
                out_disk.append(ev)
        return out_disk

    def seal_journal(self, manifest_path: Path | str | None = None) -> dict[str, Any]:
        """Flush, write SHA-256 manifest, and lock the closed journal owner-only read-only (chmod 0400)."""
        with self._lock:
            if self._journal_fh is not None:
                self._journal_fh.flush()
                os.fsync(self._journal_fh.fileno())
                self._journal_fh.close()
                self._journal_fh = None
            elif not self.journal_path.exists():
                self.journal_path.parent.mkdir(parents=True, exist_ok=True)
                fd_empty = os.open(str(self.journal_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                os.close(fd_empty)

            journal_bytes = self.journal_path.read_bytes()
            journal_sha256 = _sha256_bytes(journal_bytes)
            mpath = (
                Path(manifest_path).expanduser().resolve()
                if manifest_path is not None
                else self.journal_path.with_name(f"{self.journal_path.stem}.manifest.json")
            )
            manifest = {
                "ok": True,
                "schemaVersion": "1.0.0",
                "sealedAtUtc": _utc_now_iso(),
                "journalPath": str(self.journal_path),
                "manifestPath": str(mpath),
                "journalSha256": journal_sha256,
                "journalBytes": len(journal_bytes),
                "totalEvents": self._total_events,
                "lastSeq": self._seq,
                "requestsCaptured": self._requests_captured,
                "sseEventsCaptured": self._sse_events_captured,
                "opaqueBlobsPreserved": self._opaque_blobs_preserved,
                "bytesCaptured": self._bytes_captured,
                "fileMode": "0400",
            }
            mpath.parent.mkdir(parents=True, exist_ok=True)
            manifest_bytes = (json.dumps(manifest, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
            fd_m = os.open(str(mpath), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd_m, "wb") as mfh:
                mfh.write(manifest_bytes)
                mfh.flush()
                os.fsync(mfh.fileno())
            os.chmod(self.journal_path, 0o400)
            os.chmod(mpath, 0o400)
            self._sealed = True
            return manifest

    def __enter__(self) -> "LocalPassthroughLogger":
        self.start()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.stop()
        if self._owned_tmpdir is not None:
            self._owned_tmpdir.cleanup()
