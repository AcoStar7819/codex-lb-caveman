# Claude proxy specification

## Purpose

Route Responses traffic of opted-in API keys to an operator-configured Anthropic-format Claude Code proxy as Claude Opus 5.5 at medium effort, translating the protocol in both directions.

## Requirements

### Requirement: Claude proxy settings
The dashboard settings SHALL expose a Claude proxy base URL and API key. The API key MUST be stored encrypted and MUST NOT be returned by any read; reads MUST report only whether a key is configured. Writing an empty URL or key MUST clear it, and omitting a field MUST preserve it.

#### Scenario: Configure proxy
- **WHEN** an operator saves a URL and API key
- **THEN** reads return the URL and `apiKeyConfigured: true` without the key value

### Requirement: Claude-routed Responses requests
HTTP Responses requests authenticated by a Claude-Proxy-enabled key SHALL be sent to `<url>/v1/messages` in Anthropic Messages format with model `claude-opus-5-5`, adaptive thinking and effort `medium`, regardless of the requested model or reasoning effort. The proxy MUST translate the Anthropic response back into the Responses format: SSE events for streaming requests and a response object for non-streaming requests. Text, reasoning summaries, function calls and custom tool calls MUST round-trip, and Anthropic thinking blocks MUST be returned as reasoning items whose opaque content is replayed to Claude on the next turn.

#### Scenario: Streaming Codex turn
- **WHEN** an enabled key posts a streaming Responses request for any model and effort
- **THEN** the upstream request targets `claude-opus-5-5` with effort `medium`
- **AND** the client receives `response.created`, output item events and a terminal `response.completed`

#### Scenario: Tool call round trip
- **WHEN** Claude returns a `tool_use` block
- **THEN** the client receives a `function_call` item with the same call id
- **AND** a following `function_call_output` is sent to Claude as a `tool_result`

#### Scenario: Proxy not configured
- **WHEN** an enabled key sends a request while the URL or API key is missing
- **THEN** the proxy responds 503 `claude_proxy_not_configured` without contacting any upstream

### Requirement: Claude-routed key usage accounting
Claude-routed requests SHALL reserve and settle API-key usage with the Anthropic-reported tokens and MUST release the reservation when the request fails before usage is known. Disabled keys MUST NOT be affected.

#### Scenario: Upstream error
- **WHEN** the Claude proxy returns an HTTP error
- **THEN** the client receives an OpenAI-shaped error with the upstream status
- **AND** the reservation is released

### Requirement: WebSocket fallback
Responses WebSocket handshakes authenticated by an enabled key SHALL be refused with HTTP 426 so the client retries over HTTP.

#### Scenario: Codex websocket
- **WHEN** an enabled key opens the Responses WebSocket
- **THEN** the handshake is denied with 426
