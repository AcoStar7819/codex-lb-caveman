## ADDED Requirements

### Requirement: Per-key Claude Proxy setting
API-key create, update and read operations SHALL support a boolean `claudeProxyEnabled`. New and existing keys MUST default to false. Omitting the field on update MUST preserve its value. The Limits section of key creation and editing MUST display a checkbox labelled `Claude Proxy` next to the Caveman checkbox.

#### Scenario: Enable and reload
- **WHEN** an operator enables Claude Proxy and saves a key
- **THEN** subsequent reads and authenticated requests use the enabled policy

#### Scenario: Preserve on partial update
- **WHEN** an enabled key is updated without the Claude Proxy field
- **THEN** it remains enabled
