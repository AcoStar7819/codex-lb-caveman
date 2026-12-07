# Claude Proxy context

## Purpose

Lets an operator point individual API keys at a Claude Code proxy (any endpoint speaking the Anthropic Messages API) while Codex keeps talking the Responses protocol to codex-lb.

## Decisions

- **Fixed model and effort.** The requirement is "always Opus 5.5 medium", so the requested `model` and `reasoning.effort` are ignored. Opus 5.5 cannot disable thinking; `thinking: {type: "adaptive", display: "summarized"}` and `output_config.effort: "medium"` are sent. Summaries appear in Codex as reasoning summaries.
- **Raw HTTP through the shared aiohttp pool** instead of the Anthropic SDK: codex-lb is a wire-level proxy, all upstream egress goes through `lease_model_source_session` (shared TLS/SOCKS/telemetry), and the target is an operator-supplied base URL.
- **Thinking replay.** Opus 5.5 expects thinking blocks to be passed back unchanged. Each `thinking`/`redacted_thinking` block becomes a Responses `reasoning` item whose `encrypted_content` is `claude-proxy:v1:` + base64(JSON block). Codex replays it on the next turn and the translator restores the block. Foreign `encrypted_content` (OpenAI reasoning) is dropped.
- **Tool choice.** Forced `tool_choice` is rejected by Opus 5.5, so `required` and named choices become `auto`; `none` stays `none`.
- **Prompt caching.** No `cache_control` is sent. Claude Code proxies mark the last block with their own `cache_control` (for example `ttl: "1h"`), and a top-level `cache_control` with a different TTL on the same block is rejected with a 400, so caching is left to the proxy.
- **WebSocket.** Codex prefers WebSocket; enabled keys get 426 at the handshake, which is Codex's HTTP fallback trigger.

## Failure modes

- Missing URL or key: 503 `claude_proxy_not_configured`.
- Upstream non-2xx: the same status with `claude_proxy_upstream_error` (before streaming) or `response.failed` (after the stream started).
- `stop_reason: max_tokens`: `response.incomplete` with reason `max_output_tokens`.
- Built-in Responses tools without an Anthropic equivalent (`web_search`, `local_shell`, `image_generation`, ...) are dropped from the tool list.
- Chat Completions and `/responses/compact` are not routed to Claude. If the flag is turned off mid-conversation, Claude reasoning items left in Codex history are stripped before the OpenAI path forwards them.

## Example

Codex request: `{"model":"gpt-5.5","reasoning":{"effort":"xhigh"},"input":[{"type":"message","role":"user","content":[{"type":"input_text","text":"hi"}]}],"stream":true}`

Upstream: `POST <url>/v1/messages` with `{"model":"claude-opus-5-5","max_tokens":64000,"stream":true,"thinking":{"type":"adaptive","display":"summarized"},"output_config":{"effort":"medium"},"messages":[{"role":"user","content":[{"type":"text","text":"hi"}]}]}`.
