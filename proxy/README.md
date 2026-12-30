# Authenticated model proxy

Small bearer-token proxy in front of an OpenAI-compatible local model server
(Ollama or Strata).

- listens on `0.0.0.0:8081`
- accepts only `POST /v1/chat/completions`
- requires `Authorization: Bearer <token>` from `/etc/kestrel-ai-proxy/token`
- rate-limits each source IP to 12 requests/minute
- caps request bodies at 2 MB
- forwards to `AI_PROXY_UPSTREAM` (default `http://127.0.0.1:11434`)
- optionally writes Prometheus textfile metrics to `AI_PROXY_METRICS_FILE`:
  requests by HTTP status, request-duration histogram, active requests,
  prompt/completion/reasoning token totals and usage-response count for
  non-streaming JSON responses. Metrics contain no prompts or credentials.

The proxy is intended to sit behind a Cloudflare Tunnel or another authenticated
ingress. Do not expose ports 8081 or 8080 directly to the internet.

## Install on the GPU host

```bash
install -d -m 0750 /etc/kestrel-ai-proxy /opt/kestrel-ai-proxy
openssl rand -hex 32 > /etc/kestrel-ai-proxy/token
chmod 0600 /etc/kestrel-ai-proxy/token
install -m 0755 proxy.py /opt/kestrel-ai-proxy/proxy.py
install -m 0644 ai-reviewer-proxy.service /etc/systemd/system/kestrel-ai-proxy.service
systemctl daemon-reload
systemctl enable --now kestrel-ai-proxy
```

Store the same token as `AI_REVIEW_API_KEY` in each consuming repository.
Set `AI_REVIEW_ENDPOINT=https://<reviewer-host>/v1/chat/completions`.

## Strata (current VM 101 deployment)

The production reviewer on VM 101 runs Qwen4-35B-A3B Compact through Strata on
an RTX 4070 Ti Super 16 GB. Strata listens on loopback port 8080, and the proxy
is configured with the environment file in `/etc/kestrel-ai-proxy/env`
(`0600 root:root`):

```sh
AI_PROXY_UPSTREAM=http://127.0.0.1:8080
AI_PROXY_METRICS_FILE=/var/lib/prometheus/node-exporter/kestrel_ai_proxy.prom
```

Install the model service unit and enable it:

```bash
install -m 0644 strata-ai.service /etc/systemd/system/strata-ai.service
systemctl daemon-reload
systemctl disable --now ollama.service
systemctl enable --now strata-ai.service
systemctl restart kestrel-ai-proxy
```

`strata-ai.service` runs the installed Qwen4 Compact profile with 32K context,
two request slots (`--parallel 2`), and `--offline`; it conflicts with
`ollama.service` so only one GPU model server can run at a time. Verify:

```bash
curl -fsS http://127.0.0.1:8080/v1/models
curl -fsS -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8081/v1/chat/completions
# expected: 401 without the proxy token
```

The Strata OpenAI server accepts the legacy `qwen2.5-coder:3b` model name and
serves the loaded model, so existing `AI_REVIEW_MODEL` repository secrets do not
need to change.

### Telemetry

Strata exposes its usage and speed counters at
`http://127.0.0.1:8080/metrics?format=prometheus` (llama.cpp/vLLM-compatible names plus
`strata:*` totals, prompt/decode throughput, latency histograms, slots and
hardware facts). On VM 101 a 1-second `strata-ai-metrics.timer` copies that
output plus `kestrel_ai_service_up` gauges into
`/var/lib/prometheus/node-exporter/strata_ai.prom`. The proxy writes its own
`kestrel_ai_proxy_*` metrics to
`/var/lib/prometheus/node-exporter/kestrel_ai_proxy.prom`. Node exporter serves
both textfiles on `:9100`, and Falcon Prometheus scrapes them through the
existing 1-second `guest-node` job. The Falcon `Clust01 AI Telemetry` dashboard
(`uid=clust01-ai`) charts request/token usage, decode/prefill speed, queue depth,
latency percentiles, proxy errors and decode tokens per watt.

### Rollback to Ollama

```bash
systemctl disable --now strata-ai.service
systemctl enable --now ollama.service
sed -i '/^AI_PROXY_UPSTREAM=/d' /etc/kestrel-ai-proxy/env   # default is :11434
systemctl restart kestrel-ai-proxy
curl -fsS http://127.0.0.1:11434/api/tags
```

Keep the `/etc/kestrel-ai-proxy/token` value unchanged during rollback.
