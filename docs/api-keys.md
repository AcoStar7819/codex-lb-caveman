# API Key Authentication

API key auth is **disabled by default**. In that mode, only local requests to the protected proxy routes can
proceed without a key; non-local requests are rejected until proxy authentication is configured. Enable it in
**Settings → API Key Auth** on the dashboard when clients connect remotely or through Docker, VM, or container
networking that appears non-local to the service.

When enabled, clients must pass a valid API key as a Bearer token:

```
Authorization: Bearer sk-clb-...
```

## Protected routes

The protected proxy routes covered by this setting are:

- `/v1/*` (except `/v1/usage`, which always requires a valid key)
- `/backend-api/codex/*`
- `/backend-api/transcribe`

## Creating keys

Dashboard → API Keys → Create. The full key is shown **only once** at creation. Keys support optional expiration, model restrictions, and rate limits (tokens / cost per day / week / month).

Keys can also be scoped to specific accounts, so a key draws quota only from the accounts assigned to it:

![API keys with assigned accounts](screenshots/apis-assigned-accounts.jpg)

## Reasoning effort policies

A key can either enforce one reasoning effort or allow a selected non-empty set of client-requested efforts.
Leave the allowed-efforts selection empty to keep the existing unrestricted behavior. A request that explicitly
sets an effort outside its key's allowlist receives a `403 reasoning_effort_not_allowed` response. Requests that
omit a reasoning effort continue to use the model or upstream default.

The policy evaluates the effort selected by the client, including supported model aliases such as `-xhigh`.
Each configured effort is distinct: allowing `high` does not allow `xhigh`, and allowing `max` does not allow
`ultra`. The proxy still rewrites an allowed `ultra` request to the upstream wire value `max`.

![API key reasoning-effort policy](screenshots/apis-reasoning-efforts.jpg)

For wiring keys into each client, see [Client Setup](client-setup.md).

---

*Spec: [api-keys](https://github.com/Soju06/codex-lb/tree/main/openspec/specs/api-keys)*

## Caveman token usage

In an API key's **Limits** section, enable **Caveman (Less token usage)** to request shorter answers and compress suitable JSON tool results. The setting is off by default and applies only to that key.

The Docker image includes the official Caveman Engine. `codex-lb` runs and cleans up the engine inside the same container; no extra container, exposed port, Caveman account or client plugin is needed. Rebuild and recreate your existing container to install the updated image, preserving the existing data volume.

Compression uses reversible TOON tables for uniform JSON arrays. Code, tool arguments, instructions, images and irregular JSON stay unchanged. If compression is unavailable, requests retain their original context. Short-answer guidance still applies. This is not a hard token cap or a guaranteed billing reduction.

For non-Docker installs, input compression requires `caveman-engine` on PATH. Exact-text consumers should leave the option disabled because table encoding preserves values rather than JSON formatting.

See the governing [Caveman context specification](../openspec/specs/caveman-context/spec.md) and [integration context](../openspec/specs/caveman-context/context.md).

## Claude Proxy

In an API key's **Limits** section, enable **Claude Proxy** to send that key's Codex Responses requests to a Claude Code proxy that speaks the Anthropic Messages API. Set the proxy base URL and API key in **Settings → Advanced → Claude Proxy**; the key is stored encrypted and is never shown again.

Every routed request runs on Claude Opus 5.5 at `medium` effort, whatever model or reasoning effort the client selected. Answers, reasoning summaries and tool calls are converted back to the Responses format, so Codex needs no configuration change. WebSocket connections for these keys are refused with HTTP 426 and Codex falls back to HTTP. Chat Completions and remote compaction are not routed to Claude.

Usage is recorded in request logs as `claude-opus-5-5` and settles key limits with the tokens Claude reports.

See the governing [Claude proxy specification](../openspec/specs/claude-proxy/spec.md) and [context](../openspec/specs/claude-proxy/context.md).
