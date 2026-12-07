# Tasks

## 1. Persistence and settings

- [x] 1.1 Migration: `api_keys.claude_proxy_enabled`, `dashboard_settings.claude_proxy_url`, `dashboard_settings.claude_proxy_api_key_encrypted`.
- [x] 1.2 Key flag through schemas, service, repository and API.
- [x] 1.3 Settings endpoints `GET/PUT /api/settings/claude-proxy`.

## 2. Proxy

- [x] 2.1 Responses -> Anthropic request translation and Anthropic -> Responses stream translation.
- [x] 2.2 Route enabled keys in `/responses` and `/v1/responses`; refuse WebSocket with 426; usage settlement and request log.

## 3. Dashboard

- [x] 3.1 Claude Proxy checkbox in create/edit dialogs; settings card for URL and key.

## 4. Verification

- [x] 4.1 Unit/integration tests, lint and type checks.
- [ ] 4.2 Strict OpenSpec validation (`openspec validate --specs`) and a live check against the real Claude proxy.
