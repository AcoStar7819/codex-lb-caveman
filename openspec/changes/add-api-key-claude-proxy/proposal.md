# Proposal

## Why

Operators want selected API keys to run Codex traffic on Claude Opus 5.5 through an existing Claude Code proxy (Anthropic Messages format), without changing the Codex client configuration.

## What Changes

- Add a default-off `Claude Proxy` checkbox next to the Caveman checkbox in API-key create/edit Limits.
- Add dashboard settings for the Claude proxy base URL and API key (key stored encrypted, never returned).
- For enabled keys, HTTP Responses requests (`/backend-api/codex/responses`, `/v1/responses`) are translated to Anthropic Messages, always sent as `claude-opus-5-5` with adaptive thinking and `medium` effort regardless of the requested model or reasoning effort, and the Anthropic stream is translated back into Responses SSE / JSON.
- Responses WebSocket handshakes for enabled keys are refused with 426 so Codex falls back to HTTP.

## Capabilities

### New Capabilities

- `claude-proxy`: Per-key routing of Responses traffic to an Anthropic-format proxy with format translation.

### Modified Capabilities

- `api-keys`: Persist and expose the Claude Proxy flag.

## Impact

API-key and dashboard-settings schema (one migration), settings API, proxy Responses routes, dashboard forms and settings page, tests. Existing keys stay disabled. Chat Completions, compact and other endpoints are not routed to Claude. The feature is off unless an operator enables it per key; no new `CODEX_LB_*` environment setting.
