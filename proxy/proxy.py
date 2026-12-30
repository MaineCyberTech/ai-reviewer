#!/usr/bin/env python3
"""Authenticated loopback proxy in front of an OpenAI-compatible local model server.

Supports Ollama and Strata upstreams. When AI_PROXY_METRICS_FILE is set, writes
Prometheus textfile metrics atomically for node_exporter's textfile collector:
request counts by status, latency histogram, active requests, and token usage
parsed from non-streaming JSON responses.
"""
from __future__ import annotations

import hmac
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

TOKEN_FILE = Path(os.environ.get("AI_PROXY_TOKEN_FILE", "/etc/kestrel-ai-proxy/token"))
UPSTREAM = os.environ.get("AI_PROXY_UPSTREAM", "http://127.0.0.1:11434").rstrip("/")
BIND = os.environ.get("AI_PROXY_BIND", "0.0.0.0")
PORT = int(os.environ.get("AI_PROXY_PORT", "8081"))
MAX_BODY = 2 * 1024 * 1024
ALLOWED_PATHS = {"/v1/chat/completions"}
RATE_LIMIT = 12
RATE_WINDOW = 60.0
METRICS_FILE = os.environ.get("AI_PROXY_METRICS_FILE", "").strip()
LATENCY_BUCKETS = (0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 20.0, 40.0, 80.0, 160.0, 600.0)

_token = TOKEN_FILE.read_text(encoding="utf-8").strip()
if len(_token) < 32:
    raise SystemExit(f"AI proxy token is missing or too short: {TOKEN_FILE}")
_requests: dict[str, list[float]] = {}


def rate_ok(remote: str) -> bool:
    now = time.monotonic()
    history = _requests.setdefault(remote, [])
    history[:] = [stamp for stamp in history if now - stamp < RATE_WINDOW]
    if len(history) >= RATE_LIMIT:
        return False
    history.append(now)
    return True


class ProxyMetrics:
    """In-memory request counters exported as a Prometheus textfile."""

    def __init__(self, path: str) -> None:
        self.path = Path(path) if path else None
        self.lock = threading.Lock()
        self.status_counts: dict[str, int] = {}
        self.buckets = {bound: 0 for bound in LATENCY_BUCKETS}
        self.duration_sum = 0.0
        self.duration_count = 0
        self.active = 0
        self.prompt_tokens = 0
        self.completion_tokens = 0
        self.reasoning_tokens = 0
        self.total_tokens = 0
        self.usage_responses = 0
        self.last_request_timestamp = 0.0
        self._write()

    def begin(self) -> None:
        with self.lock:
            self.active += 1
            self._write_locked()

    def end(self, status: int, elapsed: float, body: bytes) -> None:
        prompt = completion = reasoning = total = 0
        have_usage = False
        if status == 200 and body:
            try:
                payload = json.loads(body.decode("utf-8"))
                usage = payload.get("usage") if isinstance(payload, dict) else None
                if isinstance(usage, dict):
                    have_usage = True
                    prompt = int(usage.get("prompt_tokens") or 0)
                    completion = int(usage.get("completion_tokens") or 0)
                    total = int(usage.get("total_tokens") or (prompt + completion))
                    details = usage.get("completion_tokens_details")
                    if isinstance(details, dict):
                        reasoning = int(details.get("reasoning_tokens") or 0)
            except (UnicodeDecodeError, ValueError, TypeError, AttributeError):
                pass
        with self.lock:
            self.active = max(0, self.active - 1)
            key = str(status)
            self.status_counts[key] = self.status_counts.get(key, 0) + 1
            self.duration_sum += max(0.0, elapsed)
            self.duration_count += 1
            for bound in LATENCY_BUCKETS:
                if elapsed <= bound:
                    self.buckets[bound] += 1
            if have_usage:
                self.prompt_tokens += prompt
                self.completion_tokens += completion
                self.reasoning_tokens += reasoning
                self.total_tokens += total
                self.usage_responses += 1
            self.last_request_timestamp = time.time()
            self._write_locked()

    def _write(self) -> None:
        with self.lock:
            self._write_locked()

    def _write_locked(self) -> None:
        if self.path is None:
            return
        lines = [
            "# HELP kestrel_ai_proxy_requests_total Requests handled by the authenticated AI proxy, by HTTP status.",
            "# TYPE kestrel_ai_proxy_requests_total counter",
        ]
        for status in sorted(self.status_counts):
            lines.append(f'kestrel_ai_proxy_requests_total{{status="{status}"}} {self.status_counts[status]}')
        lines += [
            "# HELP kestrel_ai_proxy_request_duration_seconds End-to-end proxy request duration in seconds.",
            "# TYPE kestrel_ai_proxy_request_duration_seconds histogram",
        ]
        for bound in LATENCY_BUCKETS:
            lines.append(
                f'kestrel_ai_proxy_request_duration_seconds_bucket{{le="{bound}"}} {self.buckets[bound]}'
            )
        lines.append(
            f'kestrel_ai_proxy_request_duration_seconds_bucket{{le="+Inf"}} {self.duration_count}'
        )
        lines.append(f"kestrel_ai_proxy_request_duration_seconds_sum {self.duration_sum:.6f}")
        lines.append(f"kestrel_ai_proxy_request_duration_seconds_count {self.duration_count}")
        lines += [
            "# HELP kestrel_ai_proxy_active_requests Requests currently being proxied.",
            "# TYPE kestrel_ai_proxy_active_requests gauge",
            f"kestrel_ai_proxy_active_requests {self.active}",
            "# HELP kestrel_ai_proxy_prompt_tokens_total Prompt tokens reported in proxied responses.",
            "# TYPE kestrel_ai_proxy_prompt_tokens_total counter",
            f"kestrel_ai_proxy_prompt_tokens_total {self.prompt_tokens}",
            "# HELP kestrel_ai_proxy_completion_tokens_total Generated tokens reported in proxied responses.",
            "# TYPE kestrel_ai_proxy_completion_tokens_total counter",
            f"kestrel_ai_proxy_completion_tokens_total {self.completion_tokens}",
            "# HELP kestrel_ai_proxy_reasoning_tokens_total Reasoning tokens reported in proxied responses.",
            "# TYPE kestrel_ai_proxy_reasoning_tokens_total counter",
            f"kestrel_ai_proxy_reasoning_tokens_total {self.reasoning_tokens}",
            "# HELP kestrel_ai_proxy_total_tokens_total Total tokens reported in proxied responses.",
            "# TYPE kestrel_ai_proxy_total_tokens_total counter",
            f"kestrel_ai_proxy_total_tokens_total {self.total_tokens}",
            "# HELP kestrel_ai_proxy_usage_responses_total Successful responses that included token usage.",
            "# TYPE kestrel_ai_proxy_usage_responses_total counter",
            f"kestrel_ai_proxy_usage_responses_total {self.usage_responses}",
            "# HELP kestrel_ai_proxy_last_request_timestamp_seconds Unix timestamp of the last completed request.",
            "# TYPE kestrel_ai_proxy_last_request_timestamp_seconds gauge",
            f"kestrel_ai_proxy_last_request_timestamp_seconds {self.last_request_timestamp:.3f}",
        ]
        tmp = self.path.with_name(f".{self.path.name}.tmp.{os.getpid()}")
        try:
            tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
            os.chmod(tmp, 0o644)
            os.replace(tmp, self.path)
        except OSError as exc:
            sys.stderr.write(f"proxy metrics write failed: {exc}\n")


_METRICS = ProxyMetrics(METRICS_FILE)


class Handler(BaseHTTPRequestHandler):
    server_version = "KestrelAIProxy/1.0"

    def log_message(self, fmt: str, *args) -> None:
        sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

    def reply(self, code: int, body: bytes, content_type: str = "application/json") -> None:
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
        started = getattr(self, "_metrics_started", None)
        if started is not None:
            self._metrics_started = None
            _METRICS.end(code, max(0.0, time.monotonic() - started), body)

    def do_POST(self) -> None:  # noqa: N802
        self._metrics_started = time.monotonic()
        _METRICS.begin()
        if self.path not in ALLOWED_PATHS:
            self.reply(404, b'{"error":"not found"}')
            return
        if not rate_ok(self.client_address[0]):
            self.reply(429, b'{"error":"rate limited"}')
            return
        auth = self.headers.get("Authorization", "")
        if not hmac.compare_digest(auth, "Bearer " + _token):
            self.reply(401, b'{"error":"unauthorized"}')
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self.reply(400, b'{"error":"invalid content length"}')
            return
        if length <= 0 or length > MAX_BODY:
            self.reply(413, b'{"error":"request body too large"}')
            return
        body = self.rfile.read(length)
        request = urllib.request.Request(
            UPSTREAM + self.path,
            data=body,
            method="POST",
            headers={"Content-Type": "application/json", "Accept": "application/json"},
        )
        try:
            with urllib.request.urlopen(request, timeout=600) as response:
                payload = response.read()
                code = response.status
                content_type = response.headers.get("Content-Type", "application/json")
        except urllib.error.HTTPError as exc:
            payload = exc.read()
            code = exc.code
            content_type = exc.headers.get("Content-Type", "application/json")
        except Exception as exc:  # noqa: BLE001
            self.reply(502, f'{{"error":"upstream unavailable: {exc}"}}'.encode())
            return
        self.reply(code, payload, content_type)


def main() -> None:
    server = ThreadingHTTPServer((BIND, PORT), Handler)
    print(f"kestrel-ai-proxy listening on {BIND}:{PORT} -> {UPSTREAM}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
